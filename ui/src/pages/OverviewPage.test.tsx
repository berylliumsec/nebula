import { render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { DialogProvider } from "../components/DialogSystem";
import { formatProjectModelCost, OverviewPage } from "./OverviewPage";
/* jsdom does not resolve nested CSS imports; load the owning layers directly. */
import "../base.css";
import "../components-workbench.css";

const recorded = vi.hoisted(() => ({ kinds: undefined as string[] | undefined, status: "complete", api: undefined as unknown }));
vi.mock("../state/ChromeContext", () => ({
  useChrome: () => ({ setActivityOpen: vi.fn(), toolbarHost: null }),
}));
vi.mock("../state/ThemeContext", () => ({
  useTheme: () => ({ resolvedTheme: "studio-dark" }),
}));

vi.mock("../state/WorkspaceContext", () => ({
  useWorkspaceMissions: () => ({ run: {
    id: "run-1", title: "Network review", status: recorded.status, completedTasks: 1, totalTasks: 1, spentUsd: 0.0000375,
  } }),
  useWorkspaceEvents: () => recorded.kinds?.map((kind, index) => ({
    id: kind, sequence: index, kind, occurredAt: "2026-07-14T12:00:00Z", summary: kind, payload: {},
  })) ?? [{
    id: "event-markdown",
    sequence: 7,
    kind: "task.completed",
    actor: "Nebula Core",
    occurredAt: "2026-07-14T12:00:00Z",
    summary: "**Analyst-Facing Result**\n\n- Scan prepared\n- Target: `192.168.1.1`",
    payload: {},
  }],
  useWorkspace: () => ({
    api: recorded.api,
    approvals: [],
    assets: [],
    coreState: "offline",
    engagement: { id: "project-1", name: "Markdown project" },
    findings: [],
    health: { runner: "unavailable" },
    previewMode: false,
    providers: [],
    reverifyProvider: vi.fn(),
    run: {
      id: "run-1",
      title: "Network review",
      status: "complete",
      completedTasks: 1,
      totalTasks: 1,
      spentUsd: 0.0000375,
    },
    startMission: vi.fn(),
    stopMission: vi.fn(),
  }),
}));

describe("project overview mission activity", () => {
  it("renders event summaries as Markdown", () => {
    const { container } = render(
      <MemoryRouter>
        <DialogProvider>
          <OverviewPage />
        </DialogProvider>
      </MemoryRouter>,
    );

    const activity = container.querySelector<HTMLElement>(".mission-steps");
    expect(activity).not.toBeNull();
    expect(within(activity!).getByText("Analyst-Facing Result").tagName).toBe("STRONG");
    const eventRow = activity!.querySelector(":scope > li");
    const markdownListItem = within(activity!).getByText("Scan prepared").closest("li");
    expect(markdownListItem?.parentElement?.tagName).toBe("UL");
    expect(getComputedStyle(eventRow!).display).toBe("grid");
    expect(getComputedStyle(markdownListItem!).display).toBe("list-item");
    expect(within(activity!).getByText("192.168.1.1").tagName).toBe("CODE");
    expect(screen.queryByText(/\*\*Analyst-Facing Result\*\*/)).toBeNull();
    expect(screen.getByText("$0.000038")).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Project orientation" })).toHaveTextContent("Network review is complete");
  });

  it("shows the state each Core tool and approval event reports", () => {
    recorded.kinds = ["tool.complete", "tool.running", "tool.waiting_approval", "tool.denied", "approval.expired"];
    recorded.status = "running";
    try {
      const { container } = render(<MemoryRouter><DialogProvider><OverviewPage /></DialogProvider></MemoryRouter>);
      expect([...container.querySelectorAll(".mission-steps > li")].map((step) => step.className))
        .toEqual(["complete", "running", "waiting", "stopped", "stopped"]);
    } finally { recorded.kinds = undefined; recorded.status = "complete"; }
  });

  it("formats mission costs without hiding small harness totals", () => {
    expect(formatProjectModelCost(undefined)).toBe("—");
    expect(formatProjectModelCost(0)).toBe("$0.00");
    expect(formatProjectModelCost(0.00125)).toBe("$0.0013");
    expect(formatProjectModelCost(1.25)).toBe("$1.25");
  });

  it("shows one-off events as done and what Core still works on as running", () => {
    recorded.kinds = ["context.compacted", "context.compaction_failed", "harness.usage", "run.started", "run.queued"];
    recorded.status = "running";
    const steps = () => {
      const { container, unmount } = render(<MemoryRouter><DialogProvider><OverviewPage /></DialogProvider></MemoryRouter>);
      const names = [...container.querySelectorAll(".mission-steps > li")].map((step) => step.className);
      unmount();
      return names;
    };
    try {
      expect(steps()).toEqual(["complete", "failed", "complete", "running", "queued"]);
      recorded.status = "complete";
      expect(steps()).toEqual(["complete", "failed", "complete", "complete", "complete"]);
      for (const status of ["failed", "cancelled"]) {
        recorded.status = status;
        expect(steps()).toEqual(["complete", "failed", "complete", "stopped", "stopped"]);
      }
    } finally { recorded.kinds = undefined; recorded.status = "complete"; }
  });

  it("shows the project's own Terminal state, not the host's runner field", async () => {
    const setupStatus = vi.fn(async () => ({ terminal: { status: "ready" } }));
    recorded.api = { setupStatus };
    try {
      render(<MemoryRouter><DialogProvider><OverviewPage /></DialogProvider></MemoryRouter>);
      const terminal = screen.getByText("Terminal").nextElementSibling!;
      expect(terminal).toHaveTextContent("Checking…");
      await waitFor(() => expect(terminal).toHaveTextContent("Ready"));
      expect(terminal.querySelector(".status-dot")).toHaveClass("healthy");
      expect(setupStatus).toHaveBeenCalledWith(expect.any(AbortSignal), "project-1");
    } finally { recorded.api = undefined; }
  });
});
