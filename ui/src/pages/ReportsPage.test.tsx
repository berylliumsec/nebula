import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { ReportSummary } from "../api/types";
import { DialogProvider } from "../components/DialogSystem";
import { ReportsPage } from "./ReportsPage";
import { REPORT_SELECTION_EVENT } from "../components/selection/reportSelection";

const { workspace } = vi.hoisted(() => ({
  workspace: {
    activeOperator: undefined,
    api: undefined as object | undefined,
    createOperatorProfile: vi.fn(),
    createReport: vi.fn(),
    deleteReport: vi.fn(),
    engagement: { id: "project-1", name: "Scratch Project", status: "active" },
    findings: [] as never[],
    harnesses: [] as never[],
    observations: [] as never[],
    providers: [] as never[],
    reports: [] as ReportSummary[],
    adoptConfirmedReport: vi.fn(),
    signOffReport: vi.fn(),
    updateReport: vi.fn(),
  },
}));

vi.mock("../state/WorkspaceContext", () => ({ useWorkspace: () => workspace }));
vi.mock("../components/ResourceRelationsPanel", () => ({ ResourceRelationsPanel: () => null }));
vi.mock("../state/ChromeContext", () => ({ useChrome: () => ({ toolbarHost: null, trailingToolbarHost: null }) }));
vi.mock("../diagnostics", () => ({ logCaughtDiagnostic: vi.fn(), DiagnosticErrorNotice: ({ error }: { error: string }) => <div role="alert">{error}</div> }));

function report(id: string, title: string, overrides: Partial<ReportSummary> = {}): ReportSummary {
  return {
    id,
    engagementId: "project-1",
    title,
    status: "draft",
    executiveSummary: "",
    findingIds: [],
    observationIds: [],
    fieldValues: {},
    sections: [],
    goalSessionIds: [],
    proposedEdits: [],
    metadata: {},
    noteTransforms: [],
    artifactIds: [],
    createdAt: "2026-09-20T09:00:00Z",
    updatedAt: "2026-09-20T09:00:00Z",
    revision: 1,
    ...overrides,
  };
}

function NavigateButton({ to }: { to: string }) {
  const navigate = useNavigate();
  return <button type="button" onClick={() => navigate(to)}>Navigate to {to}</button>;
}

function RouterPath() {
  return <output aria-label="Router path">{useLocation().pathname}</output>;
}

function reportsTree(route: string) {
  return <MemoryRouter initialEntries={[route]}><DialogProvider>
    <Routes><Route path="/projects/:projectId/reports/:resourceId?" element={<>
      <ReportsPage />
      <NavigateButton to="/projects/project-1/reports/report-2" />
      <NavigateButton to="/elsewhere" />
      <RouterPath />
    </>} /><Route path="*" element={<RouterPath />} /></Routes>
  </DialogProvider></MemoryRouter>;
}

function renderReports(route: string) {
  const view = render(reportsTree(route));
  // Stands in for WorkspaceContext: a new reports list re-renders the page.
  const showReports = (reports: ReportSummary[]) => { workspace.reports = reports; view.rerender(reportsTree(route)); };
  return { ...view, showReports };
}

describe("report editor", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    workspace.api = undefined;
    workspace.reports = [report("report-1", "Perimeter assessment")];
  });

  it("confirms draft deletion and keeps a cancelled draft", async () => {
    workspace.api = {};
    const user = userEvent.setup();
    renderReports("/projects/project-1/reports/report-1");
    await user.click(screen.getByRole("button", {name: "Delete report"}));
    const first = await screen.findByRole("dialog", {name: "Permanently delete Perimeter assessment?"});
    await user.click(within(first).getByRole("button", {name: "Cancel"}));
    expect(workspace.deleteReport).not.toHaveBeenCalled();
    expect(screen.getByLabelText("Router path")).toHaveTextContent("/projects/project-1/reports/report-1");

    await user.click(screen.getByRole("button", {name: "Delete report"}));
    const second = await screen.findByRole("dialog", {name: "Permanently delete Perimeter assessment?"});
    await user.click(within(second).getByRole("button", {name: "Delete report"}));
    await waitFor(() => expect(workspace.deleteReport).toHaveBeenCalledWith("report-1", "project-1", 1));
  });

  it("says beside the export and delete buttons why they failed", async () => {
    workspace.api = { renderReport: vi.fn().mockRejectedValue(new Error("PDF computation is held.")) };
    workspace.deleteReport.mockRejectedValueOnce(new Error("Core is busy"));
    const user = userEvent.setup();
    renderReports("/projects/project-1/reports/report-1");
    const actions = screen.getByRole("button", { name: "Preview" }).closest<HTMLElement>(".export-actions")!;
    await user.click(within(actions).getByRole("button", { name: "Preview" }));
    expect(await within(actions).findByRole("alert")).toHaveTextContent("PDF computation is held.");
    await user.click(within(actions).getByRole("button", { name: "Delete report" }));
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Delete report" }));
    await waitFor(() => expect(within(actions).getByRole("alert")).toHaveTextContent("Core is busy"));
  });

  it("never creates a report without its template because the templates were not read yet", async () => {
    let list!: (templates: unknown[]) => void;
    workspace.api = { listReportTemplates: vi.fn().mockReturnValueOnce(new Promise((resolve) => { list = resolve; })).mockRejectedValue(new Error("Core is busy")) };
    const user = userEvent.setup();
    renderReports("/projects/project-1/reports/report-1");
    await user.click(screen.getAllByRole("button", { name: /New report/ })[0]);
    let dialog = await screen.findByRole("dialog", { name: "New report" });
    await user.type(within(dialog).getByRole("textbox", { name: "Title" }), "Portal");
    expect(within(dialog).getByRole("button", { name: "Create report" })).toBeDisabled();
    await act(async () => list([{ id: "form", isDefault: true, spec: { name: "Customer form" } }]));
    expect(within(dialog).getByRole("combobox", { name: "Format" })).toHaveValue("form");
    expect(within(dialog).getByRole("button", { name: "Create report" })).toBeEnabled();

    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await user.click(screen.getAllByRole("button", { name: /New report/ })[0]);
    dialog = await screen.findByRole("dialog", { name: "New report" });
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("templates could not be read");
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it.each(["leaving", "cancelling"])("creates a slow report without opening it after %s", async (how) => {
    let finish!: (created: ReportSummary) => void;
    workspace.createReport.mockReturnValue(new Promise<ReportSummary>((resolve) => { finish = resolve; }));
    const user = userEvent.setup();
    renderReports("/projects/project-1/reports/report-1");
    await user.click(screen.getAllByRole("button", { name: /New report/ })[0]);
    const dialog = await screen.findByRole("dialog", { name: "New report" });
    await user.type(within(dialog).getByRole("textbox", { name: "Title" }), "Slow");
    await user.click(within(dialog).getByRole("button", { name: "Create report" }));
    if (how === "leaving") await user.click(screen.getByText("Navigate to /elsewhere"));
    else {
      await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
      await user.click(screen.getAllByRole("button", { name: /New report/ })[0]);
      await user.type(within(await screen.findByRole("dialog", { name: "New report" })).getByRole("textbox", { name: "Title" }), "Another");
    }
    const path = screen.getByLabelText("Router path").textContent;
    await act(async () => { finish(report("report-9", "Slow")); await new Promise((resolve) => setTimeout(resolve, 50)); });
    expect(workspace.createReport).toHaveBeenCalledTimes(1);
    expect(screen.getByLabelText("Router path")).toHaveTextContent(path!);
    if (how === "cancelling") expect(within(screen.getByRole("dialog", { name: "New report" })).getByRole("textbox", { name: "Title" })).toHaveValue("Another");
  });

  it.each(["/elsewhere", "/projects/project-1/reports/report-2"])("deletes a slow report without leaving %s", async (to) => {
    let finish!: () => void;
    workspace.api = {};
    workspace.reports = [report("report-1", "Perimeter assessment"), report("report-2", "Cloud review")];
    workspace.deleteReport.mockReturnValue(new Promise<void>((resolve) => { finish = resolve; }));
    const user = userEvent.setup();
    renderReports("/projects/project-1/reports/report-1");
    await user.click(screen.getByRole("button", { name: "Delete report" }));
    await user.click(within(await screen.findByRole("dialog", { name: /Permanently delete/ })).getByRole("button", { name: "Delete report" }));
    await waitFor(() => expect(workspace.deleteReport).toHaveBeenCalled());
    await user.click(screen.getByText(`Navigate to ${to}`));
    if (to !== "/elsewhere") await user.type(await screen.findByDisplayValue("Cloud review"), " draft");
    await act(async () => { finish(); await new Promise((resolve) => setTimeout(resolve, 50)); });
    expect(screen.getByLabelText("Router path")).toHaveTextContent(to);
    if (to !== "/elsewhere") expect(screen.getByDisplayValue("Cloud review draft")).toBeInTheDocument();
  });

  it("keeps final reports and unsaved edits out of the deletion path", async () => {
    workspace.api = {};
    workspace.reports = [report("report-1", "Signed report", {status: "final", revision: 4})];
    const view = renderReports("/projects/project-1/reports/report-1");
    expect(screen.queryByRole("button", {name: "Delete report"})).not.toBeInTheDocument();
    view.unmount();

    workspace.reports = [report("report-1", "Draft report")];
    renderReports("/projects/project-1/reports/report-1");
    await userEvent.setup().type(screen.getByRole("textbox", {name: "Report title"}), " v2");
    expect(screen.getByRole("button", {name: "Delete report"})).toBeDisabled();
    expect(workspace.deleteReport).not.toHaveBeenCalled();
  });

  it("previews the saved revision's rendered PDF in a dialog and keeps unsaved edits out of it", async () => {
    const pdf = new Blob(["%PDF-1.7"], {type: "application/pdf"});
    const api = {
      renderReport: vi.fn().mockResolvedValue({id: "render-1", status: "completed", warnings: []}),
      getReportRender: vi.fn(),
      downloadReportPdf: vi.fn().mockResolvedValue(pdf),
    };
    workspace.api = api;
    workspace.reports = [report("report-1", "Perimeter assessment", {revision: 3})];
    // Stands in for the blob: URL; jsdom gives blob: and about:blank frames an
    // opaque origin, which breaks the shared localStorage cleanup.
    const createUrl = vi.fn(() => "http://localhost:3000/preview-1.pdf");
    const revokeUrl = vi.fn();
    const original = {create: URL.createObjectURL, revoke: URL.revokeObjectURL};
    URL.createObjectURL = createUrl;
    URL.revokeObjectURL = revokeUrl;
    const user = userEvent.setup();
    renderReports("/projects/project-1/reports/report-1");

    await user.click(screen.getByRole("button", {name: "Preview"}));
    const dialog = await screen.findByRole("dialog", {name: "Perimeter assessment"});
    expect(api.renderReport).toHaveBeenCalledWith("report-1", 3);
    expect(within(dialog).getByText(/Saved revision 3/)).toBeInTheDocument();
    expect(within(dialog).getByTitle("PDF preview of Perimeter assessment, revision 3")).toHaveAttribute("src", "http://localhost:3000/preview-1.pdf");
    expect(within(dialog).getByRole("link", {name: /Download PDF/})).toHaveAttribute("download", "Perimeter-assessment.pdf");
    expect(createUrl).toHaveBeenCalledWith(pdf);

    await user.click(within(dialog).getByRole("button", {name: "Close report preview"}));
    expect(screen.queryByRole("dialog", {name: "Perimeter assessment"})).not.toBeInTheDocument();
    expect(revokeUrl).toHaveBeenCalledWith("http://localhost:3000/preview-1.pdf");

    await user.type(screen.getByRole("textbox", {name: "Report title"}), " v2");
    expect(screen.getByRole("button", {name: "Preview"})).toBeDisabled();
    expect(screen.getByRole("button", {name: "Preview"})).toHaveAttribute("title", "Save the report before previewing");
    expect(api.renderReport).toHaveBeenCalledTimes(1);
    URL.createObjectURL = original.create;
    URL.revokeObjectURL = original.revoke;
  });

  it("opens Butler's exact review revision for operator attestation and refuses stale links", async () => {
    workspace.reports = [report("report-1", "Perimeter assessment", {status: "review", revision: 3})];
    renderReports("/projects/project-1/reports/report-1?butler_signoff=3");
    const dialog = await screen.findByRole("dialog", {name: "Sign off final report"});
    expect(within(dialog).getByRole("textbox", {name: "Attestation"})).toHaveValue("I reviewed this report and approve it as the final record.");
    expect(workspace.signOffReport).not.toHaveBeenCalled();
    expect(screen.getByLabelText("Router path")).toHaveTextContent("/projects/project-1/reports/report-1");
    const user = userEvent.setup();
    await user.click(within(dialog).getByRole("button", {name: "Cancel"}));
    expect(screen.queryByRole("dialog", {name: "Sign off final report"})).not.toBeInTheDocument();
  });

  it("does not open operator sign-off for a stale Butler revision", async () => {
    workspace.reports = [report("report-1", "Perimeter assessment", {status: "review", revision: 4})];
    renderReports("/projects/project-1/reports/report-1?butler_signoff=3");
    expect(await screen.findByRole("alert")).toHaveTextContent("report changed before sign-off");
    expect(screen.queryByRole("dialog", {name: "Sign off final report"})).not.toBeInTheDocument();
  });

  it("keeps keystrokes typed while a save is in flight and leaves them unsaved", async () => {
    let resolve!: (value: ReportSummary) => void;
    workspace.updateReport.mockImplementation(() => new Promise<ReportSummary>((resolveSave) => { resolve = resolveSave; }));
    const user = userEvent.setup();
    renderReports("/projects/project-1/reports/report-1");

    const summary = screen.getByPlaceholderText(/Summarize scope/);
    await user.type(summary, "Perimeter is exposed");
    await user.click(screen.getByRole("button", { name: "Save report" }));
    expect(workspace.updateReport).toHaveBeenCalledWith("report-1", expect.objectContaining({ executiveSummary: "Perimeter is exposed", expectedRevision: 1 }));
    expect(screen.getByRole("button", { name: "Saving…" })).toBeDisabled();

    await user.type(summary, " on port 443");
    const saved = report("report-1", "Perimeter assessment", { executiveSummary: "Perimeter is exposed", revision: 2 });
    workspace.reports = [saved];
    resolve(saved);

    await waitFor(() => expect(screen.getByRole("button", { name: "Save report" })).toBeEnabled());
    expect(summary).toHaveValue("Perimeter is exposed on port 443");
    expect(screen.getByText("Unsaved changes")).toBeVisible();
  });

  it.each(["before", "after"])("leaves a report edited %s another report's slow save finishes alone", async (typed) => {
    let finish!: (value: ReportSummary) => void;
    workspace.updateReport.mockImplementation(() => new Promise<ReportSummary>((resolve) => { finish = resolve; }));
    const cloud = report("report-2", "Cloud review");
    workspace.reports = [report("report-1", "Perimeter assessment"), cloud];
    const user = userEvent.setup();
    const { showReports } = renderReports("/projects/project-1/reports/report-1");
    await user.type(screen.getByRole("textbox", { name: "Report title" }), " v2");
    await user.click(screen.getByRole("button", { name: "Save report" }));
    await user.click(screen.getByRole("button", { name: "Navigate to /projects/project-1/reports/report-2" }));
    await user.click(within(await screen.findByRole("dialog", { name: "Discard unsaved changes?" })).getByRole("button", { name: "Discard changes" }));
    const title = await screen.findByDisplayValue("Cloud review");
    if (typed === "before") await user.type(title, " draft");
    const saved = report("report-1", "Perimeter assessment v2", { revision: 2 });
    await act(async () => { showReports([saved, cloud]); finish(saved); });
    if (typed === "after") await user.type(title, " draft");
    // An agent's change to the open report arrives over the operator's edits.
    await act(async () => { showReports([saved, { ...cloud, executiveSummary: "Agent text", revision: 2 }]); });
    expect(title).toHaveValue("Cloud review draft");
    expect(screen.getByText("Unsaved changes")).toBeVisible();
  });

  it("shows what a slow save stored in a report reopened before it finished", async () => {
    let finish!: (value: ReportSummary) => void;
    workspace.updateReport.mockImplementation(() => new Promise<ReportSummary>((resolve) => { finish = resolve; }));
    const cloud = report("report-2", "Cloud review");
    workspace.reports = [report("report-1", "Perimeter assessment"), cloud];
    const user = userEvent.setup();
    const { showReports } = renderReports("/projects/project-1/reports/report-1");
    await user.type(screen.getByRole("textbox", { name: "Report title" }), " v2");
    await user.click(screen.getByRole("button", { name: "Save report" }));
    await user.click(screen.getByRole("button", { name: "Navigate to /projects/project-1/reports/report-2" }));
    await user.click(within(await screen.findByRole("dialog", { name: "Discard unsaved changes?" })).getByRole("button", { name: "Discard changes" }));
    await screen.findByDisplayValue("Cloud review");
    await user.click(within(screen.getByRole("navigation", { name: "Reports" })).getByTitle("Perimeter assessment"));
    await waitFor(() => expect(screen.getByLabelText("Router path")).toHaveTextContent("/projects/project-1/reports/report-1"));
    await waitFor(() => expect(screen.getByRole("textbox", { name: "Report title" })).toHaveValue("Perimeter assessment"));
    const saved = report("report-1", "Perimeter assessment v2", { revision: 2 });
    await act(async () => { showReports([saved, cloud]); finish(saved); });
    expect(screen.getByRole("textbox", { name: "Report title" })).toHaveValue("Perimeter assessment v2");
  });

  it("asks before a route change discards unsaved edits, like the in-page list does", async () => {
    workspace.reports = [report("report-1", "Perimeter assessment"), report("report-2", "Internal assessment")];
    const user = userEvent.setup();
    renderReports("/projects/project-1/reports/report-1");

    await user.type(screen.getByRole("textbox", { name: "Report title" }), " v2");
    await user.click(screen.getByRole("button", { name: "Navigate to /projects/project-1/reports/report-2" }));

    const prompt = await screen.findByRole("dialog", { name: "Discard unsaved changes?" });
    await user.click(within(prompt).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.getByLabelText("Router path")).toHaveTextContent("/projects/project-1/reports/report-1"));
    expect(screen.getByRole("textbox", { name: "Report title" })).toHaveValue("Perimeter assessment v2");

    await user.click(screen.getByRole("button", { name: "Navigate to /projects/project-1/reports/report-2" }));
    const secondPrompt = await screen.findByRole("dialog", { name: "Discard unsaved changes?" });
    await user.click(within(secondPrompt).getByRole("button", { name: "Discard changes" }));
    await waitFor(() => expect(screen.getByRole("textbox", { name: "Report title" })).toHaveValue("Internal assessment"));
    expect(screen.getByLabelText("Router path")).toHaveTextContent("/projects/project-1/reports/report-2");
  });
});

describe("template report workspace", () => {
  // A made-up program; Nebula ships no real program's form.
  const template: NonNullable<ReportSummary["template"]> = {
    format: "nebula-report-template/v1", name: "Example Bounty", version: "1", description: "", source: {}, limitEnforcement: "sign_off",
    fields: [
      { key: "surface", label: "Surface", kind: "radio", required: true, options: [{ value: "app", label: "Application" }, { value: "web", label: "Web" }], locked: false, help: "", multiple: false, assembledFromSections: false },
      { key: "area", label: "Area", kind: "select", required: true, options: [], optionsBy: { field: "surface", map: { app: [{ value: "a1", label: "Parser" }], web: [{ value: "w1", label: "Login", group: "Auth" }] } }, locked: false, help: "", multiple: false, assembledFromSections: false },
      { key: "body", label: "Body", kind: "textarea", required: true, minLength: 5, maxLength: 500, options: [], locked: false, help: "", multiple: false, assembledFromSections: true },
    ],
    sections: [{ key: "steps", heading: "Steps", guidance: "Numbered steps", required: true, scaffold: "", targetField: "body" }],
    assembly: { body: { sections: ["steps"], headingStyle: "plain", separator: "\n\n" } },
  };

  beforeEach(() => {
    vi.clearAllMocks();
    workspace.reports = [report("report-1", "Login bypass", {
      templateId: "template-1", template, fieldValues: { surface: "app" },
      sections: [{ key: "steps", heading: "Steps", body: "1. Open the app\n2. Submit" }],
      proposedEdits: [{ id: "edit-1", sectionKey: "steps", original: "2. Submit", proposed: "2. Submit twice", request: "be exact", sources: ["goal outcome"], createdBy: "butler", createdAt: "2026-12-13T09:00:00Z", baseRevision: 1 }],
    })];
  });

  it.each(["untouched", "edited"])("keeps the open, %s report when an earlier report's save answers late", async (state) => {
    const make = (id: string, title: string, body: string) => report(id, title, { templateId: "template-1", template, fieldValues: { surface: "app" }, sections: [{ key: "steps", heading: "Steps", body }] });
    workspace.api = undefined;
    workspace.updateReport.mockReset();
    workspace.reports = [make("report-1", "Report A", "A text"), make("report-2", "Report B", "B text")];
    const user = userEvent.setup();
    renderReports("/projects/project-1/reports/report-1");
    let answer!: (value: ReportSummary) => void;
    workspace.updateReport.mockImplementationOnce(() => new Promise<ReportSummary>((done) => { answer = done; }));
    await user.click(screen.getByRole("button", { name: "Edit Steps" }));
    await user.type(screen.getByRole("textbox", { name: "Steps text" }), " edited");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await user.click(screen.getByRole("button", { name: /Report B/ }));
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Discard changes" }));
    const title = () => screen.getByRole("textbox", { name: "Report title" });
    await waitFor(() => expect(title()).toHaveValue("Report B"));
    // One answer is enough.
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    if (state === "edited") await user.type(title(), " draft");
    await act(async () => { answer({ ...make("report-1", "Report A", "A text edited"), revision: 2 }); });
    expect(title()).toHaveValue(state === "edited" ? "Report B draft" : "Report B");
    if (state === "untouched") return;
    // B's own unsaved edit is still guarded.
    await user.click(screen.getByRole("button", { name: /Report A/ }));
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
  });

  it("shows the template's fields, follows a dependent choice and saves the values", async () => {
    const resolveReportEdit = vi.fn().mockResolvedValue(report("report-1", "Login bypass", { revision: 2 }));
    workspace.api = { resolveReportEdit, listChatSessions: vi.fn().mockResolvedValue({ items: [] }) };
    const user = userEvent.setup();
    renderReports("/projects/project-1/reports/report-1");
    expect(screen.getByRole("radio", { name: "Application" })).toBeChecked();
    const area = screen.getByRole("combobox", { name: /^Area/ });
    expect(within(area).getByRole("option", { name: "Parser" })).toBeInTheDocument();
    await user.click(screen.getByRole("radio", { name: "Web" }));
    expect(within(area).getByRole("option", { name: "Login" })).toBeInTheDocument();
    expect(within(area).queryByRole("option", { name: "Parser" })).not.toBeInTheDocument();
    expect(screen.getByText("Unsaved changes")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(workspace.updateReport).toHaveBeenCalledWith("report-1", expect.objectContaining({
      expectedRevision: 1, fieldValues: { surface: "web" },
      sections: [{ key: "steps", heading: "Steps", body: "1. Open the app\n2. Submit" }],
    }));
  });

  it("opens a change request for selected text and applies an accepted proposal through Core", async () => {
    const accepted = report("report-1", "Login bypass", { revision: 2 });
    const resolveReportEdit = vi.fn().mockResolvedValue(accepted);
    workspace.api = { resolveReportEdit, listChatSessions: vi.fn().mockResolvedValue({ items: [] }) };
    const user = userEvent.setup();
    renderReports("/projects/project-1/reports/report-1");
    const prose = screen.getAllByText(/1\. Open the app/).find((element) => element.dataset.selectionSourceKind);
    expect(prose).toHaveAttribute("data-selection-source-kind", "report_section");
    expect(prose).toHaveAttribute("data-selection-source-id", "report-1:steps");
    window.dispatchEvent(new CustomEvent(REPORT_SELECTION_EVENT, { detail: { sourceId: "report-1:steps", text: "Open the app", truncated: false } }));
    expect(await screen.findByRole("textbox", { name: "What should Butler change?" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Ask Butler" })).toBeDisabled();

    const proposal = screen.getByRole("article", { name: "Butler's proposed edit" });
    expect(within(proposal).getByText("2. Submit twice")).toBeInTheDocument();
    await user.click(within(proposal).getByRole("button", { name: "Accept" }));
    await waitFor(() => expect(resolveReportEdit).toHaveBeenCalledWith("report-1", "edit-1", { accept: true, expectedRevision: 1, proposed: undefined }));
    expect(workspace.adoptConfirmedReport).toHaveBeenCalledWith(accepted);
  });

  it("shows a proposal an agent wrote in Core without a reload", async () => {
    const base = workspace.reports[0];
    const proposed = { ...base, revision: 2, proposedEdits: [...base.proposedEdits, { id: "edit-2", sectionKey: "steps", original: "1. Open the app", proposed: "1. Open the app on iOS 18", request: "", sources: [], createdBy: "goal", createdAt: "2026-12-18T09:00:00Z", baseRevision: 1 }] };
    const getReport = vi.fn().mockResolvedValue(proposed);
    workspace.api = { getReport, listChatSessions: vi.fn().mockResolvedValue({ items: [] }) };
    const view = renderReports("/projects/project-1/reports/report-1");
    workspace.adoptConfirmedReport.mockImplementation((next: ReportSummary) => view.showReports([next]));
    expect(screen.getAllByRole("article", { name: "Butler's proposed edit" })).toHaveLength(1);
    window.dispatchEvent(new Event("focus"));
    await waitFor(() => expect(getReport).toHaveBeenCalledWith("report-1", expect.any(AbortSignal)));
    expect(await screen.findByText("1. Open the app on iOS 18")).toBeInTheDocument();
    expect(screen.getAllByRole("article", { name: "Butler's proposed edit" })).toHaveLength(2);
  });

  it("keeps unsaved typing over an agent's change and saves against the record it was typed on", async () => {
    const base = workspace.reports[0];
    const changed = { ...base, revision: 2, sections: [{ key: "steps", heading: "Steps", body: "1. Agent rewrote this" }] };
    workspace.api = { getReport: vi.fn().mockResolvedValue(changed), listChatSessions: vi.fn().mockResolvedValue({ items: [] }) };
    const user = userEvent.setup();
    const view = renderReports("/projects/project-1/reports/report-1");
    await user.click(screen.getByRole("radio", { name: "Web" }));
    view.showReports([changed]);
    expect(screen.getByRole("radio", { name: "Web" })).toBeChecked();
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(workspace.updateReport).toHaveBeenCalledWith("report-1", expect.objectContaining({ expectedRevision: 1, fieldValues: { surface: "web" } }));
  });

  const base = () => report("report-1", "Login bypass", { templateId: "template-1", template, fieldValues: { surface: "app" }, sections: [{ key: "steps", heading: "Steps", body: "1. Open" }] });
  it("keeps text typed while a template save is in flight", async () => {
    workspace.reports = [base()];
    let resolve!: (value: ReportSummary) => void;
    const user = userEvent.setup();
    const view = renderReports("/projects/project-1/reports/report-1");
    // As WorkspaceContext.updateReport: the list is updated before the save resolves.
    workspace.updateReport.mockImplementation(async () => {
      const saved = await new Promise<ReportSummary>((done) => { resolve = done; });
      view.showReports([saved]);
      return saved;
    });
    await user.click(screen.getByRole("button", { name: "Edit Steps" }));
    const area = screen.getByRole("textbox", { name: "Steps text" });
    await user.type(area, " the app");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await user.type(area, " and submit twice");
    expect(area).toHaveValue("1. Open the app and submit twice");
    resolve({ ...base(), revision: 2, sections: [{ key: "steps", heading: "Steps", body: "1. Open the app" }] });
    await waitFor(() => expect(screen.queryByText("Saving…")).not.toBeInTheDocument());
    expect(screen.getByRole("textbox", { name: "Steps text" })).toHaveValue("1. Open the app and submit twice");
  });

  it("stays stopped when Stop is pressed while Butler's thread is being prepared", async () => {
    let session!: (value: unknown) => void;
    const linked = { ...base(), goalSessionIds: ["goal-1"], metadata: { butler_thread_session_id: "thread-1" } };
    workspace.reports = [linked];
    workspace.providers = [{ id: "prov", name: "Local", local: true, permitsSensitiveData: false, capabilities: [] }] as never[];
    // As ApiClient.streamChat: fetch rejects at once on an aborted signal.
    const streamChat = vi.fn(async (_body: unknown, _on: unknown, signal: AbortSignal) => { if (signal.aborted) throw new DOMException("Aborted", "AbortError"); await new Promise(() => undefined); });
    workspace.api = {
      getReport: vi.fn().mockResolvedValue(linked), listChatSessions: vi.fn().mockResolvedValue({ items: [] }),
      getControlAssistantSession: vi.fn(() => new Promise((done) => { session = done; })),
      getChatAssistantConfig: vi.fn().mockResolvedValue({ settings: { backend: "provider", profileId: "prov", model: "m", toolsEnabled: true } }),
      getChatSession: vi.fn().mockResolvedValue({ id: "thread-1", engagementId: "project-1" }), streamChat,
    };
    const user = userEvent.setup();
    renderReports("/projects/project-1/reports/report-1");
    await user.click(screen.getByRole("button", { name: "Ask Butler to change Steps" }));
    await user.type(screen.getByRole("textbox", { name: "What should Butler change?" }), "be exact");
    await user.click(screen.getByRole("button", { name: "Ask Butler" }));
    await user.click(await screen.findByRole("button", { name: "Stop" }));
    expect(screen.queryByText(/Butler is reading the goal/)).not.toBeInTheDocument();
    session({ id: "butler" });
    await new Promise((done) => setTimeout(done, 50));
    expect(streamChat).not.toHaveBeenCalled();
    expect(screen.queryByText(/Butler is reading the goal/)).not.toBeInTheDocument();
  });

  it("stops Butler's turn in Core when Stop is pressed after it started", async () => {
    const linked = { ...base(), metadata: { butler_thread_session_id: "thread-1" } };
    workspace.reports = [linked];
    workspace.providers = [{ id: "prov", name: "Local", local: true, permitsSensitiveData: false, capabilities: [] }] as never[];
    const cancelChatTurn = vi.fn().mockResolvedValue({ id: "turn-1", status: "cancelled" });
    const streamChat = vi.fn((_body: unknown, on: (event: unknown) => void, signal: AbortSignal) => new Promise((_ok, fail) => {
      on({ type: "started", turnId: "turn-1", model: "m" });
      signal.addEventListener("abort", () => fail(new DOMException("Aborted", "AbortError")));
    }));
    workspace.api = {
      getReport: vi.fn().mockResolvedValue(linked), listChatSessions: vi.fn().mockResolvedValue({ items: [] }),
      getControlAssistantSession: vi.fn().mockResolvedValue({ id: "butler" }),
      getChatAssistantConfig: vi.fn().mockResolvedValue({ settings: { backend: "provider", profileId: "prov", model: "m", toolsEnabled: true } }),
      getChatSession: vi.fn().mockResolvedValue({ id: "thread-1", engagementId: "project-1" }), streamChat, cancelChatTurn,
    };
    const user = userEvent.setup();
    renderReports("/projects/project-1/reports/report-1");
    await user.click(screen.getByRole("button", { name: "Ask Butler to change Steps" }));
    await user.type(screen.getByRole("textbox", { name: "What should Butler change?" }), "be exact");
    await user.click(screen.getByRole("button", { name: "Ask Butler" }));
    await waitFor(() => expect(streamChat).toHaveBeenCalled());
    await user.click(await screen.findByRole("button", { name: "Stop" }));
    await waitFor(() => expect(screen.queryByText(/Butler is reading the goal/)).not.toBeInTheDocument());
    expect(cancelChatTurn).toHaveBeenCalledWith("turn-1");
  });

  it("stops a Butler turn whose id arrives after Stop was pressed", async () => {
    const linked = { ...base(), metadata: { butler_thread_session_id: "thread-1" } };
    workspace.reports = [linked];
    workspace.providers = [{ id: "prov", name: "Local", local: true, permitsSensitiveData: false, capabilities: [] }] as never[];
    const cancelChatTurn = vi.fn().mockResolvedValue({ id: "turn-1", status: "cancelled" });
    let send!: (event: unknown) => void;
    const streamChat = vi.fn((_body: unknown, on: (event: unknown) => void) => { send = on; return new Promise(() => undefined); });
    workspace.api = {
      getReport: vi.fn().mockResolvedValue(linked), listChatSessions: vi.fn().mockResolvedValue({ items: [] }),
      getControlAssistantSession: vi.fn().mockResolvedValue({ id: "butler" }),
      getChatAssistantConfig: vi.fn().mockResolvedValue({ settings: { backend: "provider", profileId: "prov", model: "m", toolsEnabled: true } }),
      getChatSession: vi.fn().mockResolvedValue({ id: "thread-1", engagementId: "project-1" }), streamChat, cancelChatTurn,
    };
    const user = userEvent.setup();
    renderReports("/projects/project-1/reports/report-1");
    await user.click(screen.getByRole("button", { name: "Ask Butler to change Steps" }));
    await user.type(screen.getByRole("textbox", { name: "What should Butler change?" }), "be exact");
    await user.click(screen.getByRole("button", { name: "Ask Butler" }));
    await waitFor(() => expect(streamChat).toHaveBeenCalled());
    await user.click(await screen.findByRole("button", { name: "Stop" }));
    expect(cancelChatTurn).not.toHaveBeenCalled();
    send({ type: "queued", turnId: "turn-1" });
    await waitFor(() => expect(cancelChatTurn).toHaveBeenCalledWith("turn-1"));
    expect(screen.queryByText(/Butler is reading the goal/)).not.toBeInTheDocument();
  });
});
