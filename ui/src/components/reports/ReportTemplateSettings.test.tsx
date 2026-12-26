import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";
import { startingProject } from "../../test/projectRuntimeStarting";
import { ReportTemplateSettings } from "./ReportTemplateSettings";

const workspace = vi.hoisted(() => ({ api: { listReportTemplates: vi.fn(), createReportTemplate: vi.fn(), updateReportTemplate: vi.fn(), projectRuntime: undefined as unknown }, engagement: { id: "alpha" } }));
vi.mock("../../state/WorkspaceContext", () => ({ useWorkspace: () => workspace }));
vi.mock("../DialogSystem", () => ({ useConfirmation: () => vi.fn() }));
vi.mock("../../diagnostics", () => ({ logCaughtDiagnostic: vi.fn(), rememberDiagnosticErrorPresentation: vi.fn(), DiagnosticErrorNotice: ({ error }: { error: string }) => <p role="alert">{error}</p> }));

const template = (id: string, name: string, isDefault: boolean) => ({ id, revision: 1, isDefault, rawSpec: {}, spec: { name, version: 1, fields: [], sections: [], limitEnforcement: "advisory" } });

beforeEach(() => { vi.clearAllMocks(); workspace.engagement = { id: "alpha" }; workspace.api.projectRuntime = undefined; });

it("waits for an idle project's worker instead of failing, then lists its templates", async () => {
  const starting = startingProject();
  workspace.api.projectRuntime = starting.projectRuntime;
  workspace.api.listReportTemplates.mockRejectedValueOnce(starting.unavailable("engagements/alpha/report-templates", "idle")).mockResolvedValue([template("a", "Current form", true)]);
  render(<ReportTemplateSettings />);
  expect(await screen.findByText("Loading templates…")).toBeVisible();
  expect(await screen.findByText("Current form", {}, { timeout: 4000 })).toBeVisible();
  expect(screen.queryByRole("alert")).toBeNull();
});

it("never lists one project's late templates under another project", async () => {
  let finish: (value: unknown) => void = () => undefined;
  workspace.api.listReportTemplates.mockImplementation((projectId: string) => projectId === "alpha"
    ? new Promise((resolve) => { finish = resolve; })
    : Promise.resolve([template("b", "Beta form", true)]));
  const view = render(<ReportTemplateSettings />);
  workspace.engagement = { id: "beta" };
  view.rerender(<ReportTemplateSettings />);
  await screen.findByText("Beta form");
  await act(async () => finish([template("a", "Alpha form", true)]));
  expect(screen.getByText("Beta form")).toBeVisible();
  expect(screen.queryByText("Alpha form")).toBeNull();
});

it("keeps the project's default when a template is imported before its list was read", async () => {
  workspace.api.listReportTemplates.mockRejectedValueOnce(new Error("Core is busy")).mockResolvedValue([template("a", "Current form", true)]);
  workspace.api.createReportTemplate.mockResolvedValue(template("n", "New form", false));
  render(<ReportTemplateSettings />);
  await screen.findByRole("alert");
  const spec = { format: "nebula-report-template/v1", name: "New form", sections: [{ key: "summary", heading: "Summary" }] };
  await userEvent.upload(screen.getByLabelText("Template file"), new File([JSON.stringify(spec)], "form.json", { type: "application/json" }));
  await waitFor(() => expect(workspace.api.createReportTemplate).toHaveBeenCalledWith("alpha", spec, false));
});

it("changes the default in one save, so a failure keeps the old one", async () => {
  workspace.api.listReportTemplates.mockResolvedValue([template("a", "Old form", true), template("b", "New form", false)]);
  workspace.api.updateReportTemplate.mockRejectedValue(new Error("Core is busy"));
  render(<ReportTemplateSettings />);
  await userEvent.click(await screen.findByRole("button", { name: "Make New form the default" }));
  await screen.findByRole("alert");
  expect(workspace.api.updateReportTemplate.mock.calls).toEqual([["b", 1, { isDefault: true }]]);
  expect(screen.getByRole("button", { name: "Old form is the default" })).toBeVisible();
});
