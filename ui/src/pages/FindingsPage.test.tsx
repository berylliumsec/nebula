import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { DialogProvider } from "../components/DialogSystem";
import { ApiError } from "../api/client";
import { FindingsPage } from "./FindingsPage";

const { workspace } = vi.hoisted(() => ({
  workspace: {
    assets: [] as never[],
    createFinding: vi.fn(),
    engagement: { id: "project-1", name: "Scratch Project", status: "active" },
    evidence: [] as never[],
    findings: [] as never[],
    reports: [] as never[],
    retryResource: vi.fn(),
    updateFinding: vi.fn(),
    updateReport: vi.fn(),
  },
}));

vi.mock("../state/WorkspaceContext", () => ({ useWorkspace: () => workspace }));
vi.mock("../state/WorkbenchDraftContext", () => ({ useWorkbenchDrafts: () => ({ clearFindingDraft: vi.fn(), findingDraft: undefined, requestNebulaDraft: vi.fn() }) }));
vi.mock("../components/ResourceRelationsPanel", () => ({ ResourceRelationsPanel: () => null }));
vi.mock("../state/ChromeContext", () => ({ useChrome: () => ({ toolbarHost: null, trailingToolbarHost: null }) }));
vi.mock("../diagnostics", () => ({ logCaughtDiagnostic: vi.fn(), rememberDiagnosticErrorPresentation: vi.fn(), DiagnosticErrorNotice: ({ error }: { error: string }) => <div role="alert">{error}</div> }));

describe("candidate finding dialog", () => {
  beforeEach(() => vi.clearAllMocks());

  it("stays open while the finding is being created and shows the failure inside", async () => {
    let reject!: (error: Error) => void;
    workspace.createFinding.mockImplementation(() => new Promise((_resolve, rejectCreate) => { reject = rejectCreate; }));
    const user = userEvent.setup();
    render(<MemoryRouter initialEntries={["/projects/project-1/findings"]}><DialogProvider><FindingsPage /></DialogProvider></MemoryRouter>);

    await user.click(screen.getByRole("button", { name: "New finding" }));
    const dialog = screen.getByRole("dialog", { name: "Create candidate finding" });
    await user.type(within(dialog).getByRole("textbox", { name: "Title" }), "Exposed admin panel");
    await user.click(within(dialog).getByRole("button", { name: "Create candidate" }));

    expect(within(dialog).getByRole("button", { name: "Creating…" })).toBeDisabled();
    expect(within(dialog).getByRole("button", { name: "Close candidate finding dialog" })).toBeDisabled();
    expect(within(dialog).getByRole("button", { name: "Cancel" })).toBeDisabled();
    await user.keyboard("{Escape}");
    expect(screen.getByRole("dialog", { name: "Create candidate finding" })).toBe(dialog);

    reject(new Error("Core rejected the finding."));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("Core rejected the finding.");
    expect(within(dialog).getByRole("button", { name: "Cancel" })).toBeEnabled();
    expect(workspace.createFinding).toHaveBeenCalledTimes(1);
  });
});

describe("adding a finding to a report", () => {
  const finding = {id: "f1", engagementId: "project-1", title: "XSS", description: "", severity: "high", severityRationale: "", status: "candidate", assetIds: [], evidenceIds: [], cveIds: [], cweIds: [], affectedAssetCount: 0, evidenceCount: 0, revision: 1, updatedAt: "2026-07-12T10:00:00Z", createdAt: "2026-07-12T10:00:00Z"};
  const report = (id: string, status = "draft") => ({id, title: `Report ${id}`, status, findingIds: [], revision: 1});
  const tree = () => <MemoryRouter initialEntries={["/projects/project-1/findings"]}><DialogProvider><FindingsPage /></DialogProvider></MemoryRouter>;
  const select = () => screen.getByRole("combobox", {name: "Report for finding"});
  const open = async (...ids: string[]) => {
    workspace.findings = [finding] as never[];
    workspace.reports = ids.map((id) => report(id)) as never[];
    const user = userEvent.setup();
    const view = render(tree());
    await user.click(screen.getByRole("button", {name: "Edit XSS"}));
    return {user, refresh: (...reports: ReturnType<typeof report>[]) => { workspace.reports = reports as never[]; view.rerender(tree()); }};
  };

  it("shows the day a finding was updated, not only the time", () => {
    workspace.findings = [finding] as never[];
    render(tree());
    expect(within(screen.getByRole("row", {name: /XSS/})).getByText(/Jul 12/)).toHaveAttribute("datetime", finding.updatedAt);
  });

  it("keeps the selected report when the list refreshes, chosen or preselected", async () => {
    const {user, refresh} = await open("r1", "r2");
    refresh(report("r0"), report("r1"), report("r2"));
    expect(select()).toHaveValue("r1");
    await user.selectOptions(select(), "r2");
    refresh(report("r0"), report("r1"), report("r2"));
    expect(select()).toHaveValue("r2");
  });

  it("asks for a report again when the chosen one is final, instead of switching to another", async () => {
    const {user, refresh} = await open("r1", "r2");
    await user.selectOptions(select(), "r2");
    refresh(report("r1"), report("r2", "final"));
    refresh(report("r1"), report("r2", "final"));
    expect(select()).toHaveValue("");
    expect(select()).toHaveTextContent("Choose a report");
    expect(screen.getByRole("button", {name: "Add"})).toBeDisabled();
  });

  it("reads the findings again when another window saved this one first", async () => {
    workspace.updateFinding.mockRejectedValueOnce(new ApiError("revision conflict on findings f1: expected 1, found 2", 409));
    workspace.retryResource.mockResolvedValue(undefined);
    const {user} = await open("r1");
    await user.type(screen.getByRole("textbox", {name: "Severity rationale"}), "Reachable");
    await user.click(screen.getByRole("button", {name: "Save finding"}));
    expect(await screen.findByRole("alert")).toHaveTextContent("revision conflict");
    expect(workspace.retryResource).toHaveBeenCalledWith("findings");
    expect(screen.getByRole("textbox", {name: "Severity rationale"})).toHaveValue("Reachable");
  });
});
