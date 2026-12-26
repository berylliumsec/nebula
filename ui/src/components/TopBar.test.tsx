import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as diagnostics from "../diagnostics";
import { TopBar } from "./TopBar";

const workspace = vi.hoisted(() => ({
  api: { engagementContainerTerminalPublicIp: vi.fn() },
  coreError: undefined,
  engagement: { id: "project-1" },
  reconnect: vi.fn(),
  workspaceState: "ready",
}));

vi.mock("../state/WorkspaceContext", () => ({ useWorkspace: () => workspace }));
const copy = vi.hoisted(() => vi.fn());
vi.mock("./selection", () => ({copySelectionText: copy}));
afterEach(cleanup);

describe("TopBar page title", () => {
  beforeEach(() => workspace.api.engagementContainerTerminalPublicIp.mockResolvedValue(undefined));

  it.each([
    ["/projects/project-1/workbench", "Workbench"],
    ["/projects/project-1/findings", "Findings"],
    ["/projects/project-1/findings/finding-7", "Findings"],
    ["/projects/project-1/reports/report-2", "Reports"],
    ["/projects", "Projects"],
    ["/projects/project-1", "Projects"],
    ["/projects/project-1/work/item-1", "Projects"],
    ["/projects/project-1/assets/asset-3", "Projects"],
    ["/projects/project-1/evidence", "Projects"],
    ["/projects/project-1/sources", "Projects"],
    ["/knowledge", "Projects"],
    ["/library/doc-1", "Library"],
    ["/settings", "Settings"],
    ["/", "Workbench"],
  ])("names the page that owns %s", (route, label) => {
    const { container } = render(<MemoryRouter initialEntries={[route]}><TopBar activityOpen={false} approvalsCount={0} onToggleActivity={vi.fn()} onToggleSidebar={vi.fn()} onOpenPalette={vi.fn()} setToolbarHost={vi.fn()} setTrailingToolbarHost={vi.fn()} sidebarCollapsed={false} /></MemoryRouter>);
    expect(container.querySelector(".top-bar-title strong")).toHaveTextContent(label);
    expect(screen.getByRole("group", { name: `${label} actions` })).toBeInTheDocument();
    expect(screen.getByRole("group", { name: `${label} primary action` })).toBeInTheDocument();
  });
});

it("keeps a keyboard-owned top menu open when the pointer leaves it", () => {
  const media = window.matchMedia;
  window.matchMedia = vi.fn().mockReturnValue({matches: true} as MediaQueryList);
  const leave = vi.fn();
  try {
    render(<MemoryRouter><TopBar activityOpen={false} approvalsCount={0} onToggleActivity={vi.fn()} onToggleSidebar={vi.fn()} onOpenPalette={vi.fn()} setToolbarHost={vi.fn()} sidebarCollapsed lensOpen onToggleLens={vi.fn()} onLeaveLens={leave} /></MemoryRouter>);
    const handle = screen.getByRole("button", {name: "Open top menu"});
    handle.focus();
    fireEvent.mouseLeave(screen.getByRole("banner"), {relatedTarget: document.body});
    expect(handle).toHaveFocus();
    expect(leave).not.toHaveBeenCalled();
    handle.blur();
    expect(leave).toHaveBeenCalledOnce();
  } finally {
    window.matchMedia = media;
  }
});

it.each([
  [true, 1],
  [false, 0],
])("reveals the top menu on hover only in a wide fine-pointer layout (%s)", (wide, reveals) => {
  const media = window.matchMedia;
  const query = vi.fn((value: string) => ({matches: value.includes("min-width: 761px") ? wide : true}) as MediaQueryList);
  window.matchMedia = query;
  const reveal = vi.fn();
  const toggle = vi.fn();
  try {
    render(<MemoryRouter><TopBar activityOpen={false} approvalsCount={0} onToggleActivity={vi.fn()} onToggleSidebar={vi.fn()} onOpenPalette={vi.fn()} setToolbarHost={vi.fn()} sidebarCollapsed onToggleLens={toggle} onRevealLens={reveal} /></MemoryRouter>);
    const handle = screen.getByRole("button", {name: "Open top menu"});
    fireEvent.mouseEnter(handle);
    expect(reveal).toHaveBeenCalledTimes(reveals);
    expect(query).toHaveBeenCalledWith("(min-width: 761px) and (hover: hover) and (pointer: fine)");
    // A narrow window still opens the menu by click.
    fireEvent.click(handle);
    expect(toggle).toHaveBeenCalledOnce();
  } finally {
    window.matchMedia = media;
  }
});

it("keeps the top menu open when a phone-width layout hides the focused handle", () => {
  const media = window.matchMedia;
  window.matchMedia = vi.fn().mockReturnValue({matches: true} as MediaQueryList);
  const leave = vi.fn();
  try {
    render(<MemoryRouter><TopBar activityOpen={false} approvalsCount={0} onToggleActivity={vi.fn()} onToggleSidebar={vi.fn()} onOpenPalette={vi.fn()} setToolbarHost={vi.fn()} sidebarCollapsed lensOpen onToggleLens={vi.fn()} onLeaveLens={leave} /></MemoryRouter>);
    const handle = screen.getByRole("button", {name: "Open top menu"});
    handle.focus();
    handle.style.display = "none";
    handle.blur();
    expect(leave).not.toHaveBeenCalled();
    handle.style.display = "";
    handle.focus();
    handle.blur();
    expect(leave).toHaveBeenCalledOnce();
  } finally {
    window.matchMedia = media;
  }
});

describe("TopBar public IP", () => {
  beforeEach(() => {
    copy.mockReset();
    copy.mockResolvedValue(undefined);
    workspace.api.engagementContainerTerminalPublicIp.mockReset();
    workspace.api.engagementContainerTerminalPublicIp.mockResolvedValue({
      address: "203.0.113.42",
      observedAt: "2026-09-04T10:40:00Z",
      stale: false,
    });
  });

  it("shows the active terminal container address beside Ready", async () => {
    render(<MemoryRouter><TopBar
      activityOpen={false}
      approvalsCount={0}
      onToggleActivity={vi.fn()}
      onToggleSidebar={vi.fn()}
      onOpenPalette={vi.fn()}
      setToolbarHost={vi.fn()}
      sidebarCollapsed={false}
    /></MemoryRouter>);

    const ready = screen.getByRole("button", { name: "Nebula Core ready" });
    const ip = await screen.findByRole("button", { name: /Terminal container public IP 203\.0\.113\.42/ });
    expect(ready.nextElementSibling).toBe(ip);
    expect(ip).toHaveTextContent("IP203.0.113.42");
  });

  it("reports a failed read of the address, but not a project that has none", async () => {
    const report = vi.spyOn(diagnostics, "logCaughtDiagnostic").mockReturnValue(undefined as never);
    const bar = () => render(<MemoryRouter><TopBar activityOpen={false} approvalsCount={0} onToggleActivity={vi.fn()} onToggleSidebar={vi.fn()} onOpenPalette={vi.fn()} setToolbarHost={vi.fn()} sidebarCollapsed={false} /></MemoryRouter>);
    const read = workspace.api.engagementContainerTerminalPublicIp;
    for (const expected of [{status: 503, code: "project_runtime_unavailable"}, {status: 404, code: "public_ip_unavailable"}]) {
      read.mockRejectedValue(Object.assign(new Error("no address"), expected));
      const view = bar();
      await waitFor(() => expect(read).toHaveBeenCalled());
      await act(async () => undefined);
      expect(report).not.toHaveBeenCalled();
      view.unmount();
      read.mockClear();
    }
    read.mockRejectedValue(Object.assign(new Error("broken"), {status: 500, code: "internal_error"}));
    bar();
    await waitFor(() => expect(report).toHaveBeenCalledWith("interface.container_terminal.public_ip_load_failed", expect.any(String), expect.any(Error), "container_terminal"));
    report.mockRestore();
  });

  it.each([false, true])("keeps the complete address available in a focused disclosure (copy failure %s)", async (failure) => {
    if (failure) copy.mockRejectedValue(new Error("Clipboard unavailable"));
    render(<MemoryRouter><TopBar activityOpen={false} approvalsCount={0} onToggleActivity={vi.fn()} onToggleSidebar={vi.fn()} onOpenPalette={vi.fn()} setToolbarHost={vi.fn()} sidebarCollapsed /></MemoryRouter>);
    const trigger = await screen.findByRole("button", {name: /Terminal container public IP 203\.0\.113\.42/});
    await userEvent.click(trigger);
    const dialog = await screen.findByRole("dialog", {name: "Terminal network address"});
    expect(within(dialog).getByRole("textbox", {name: "Public IP address"})).toHaveValue("203.0.113.42");
    await userEvent.click(within(dialog).getByRole("button", {name: "Copy address"}));
    expect(copy).toHaveBeenCalledWith("203.0.113.42");
    if (failure) expect(await within(dialog).findByRole("alert")).toHaveTextContent("Clipboard unavailable");
    else expect(await within(dialog).findByRole("status")).toHaveTextContent("Address copied");
    await userEvent.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(trigger).toHaveFocus();
  });

  it("never shows one project's address under another", async () => {
    const bar = () => <MemoryRouter><TopBar activityOpen={false} approvalsCount={0} onToggleActivity={vi.fn()} onToggleSidebar={vi.fn()} onOpenPalette={vi.fn()} setToolbarHost={vi.fn()} sidebarCollapsed={false} /></MemoryRouter>;
    const view = render(bar());
    await screen.findByRole("button", {name: /203\.0\.113\.42/});
    const read = workspace.api.engagementContainerTerminalPublicIp;
    read.mockReturnValue(new Promise(() => {}));
    try {
      workspace.engagement = {id: "project-2"};
      view.rerender(bar());
      await vi.waitFor(() => expect(read.mock.calls.at(-1)?.[0]).toBe("project-2"));
      expect(screen.queryByText("203.0.113.42")).not.toBeInTheDocument();
    } finally {
      workspace.engagement = {id: "project-1"};
    }
  });
});
