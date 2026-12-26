import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { DialogProvider } from "./DialogSystem";
import { StorageIntegrations } from "./StorageIntegrations";

const source = (id: string, name: string) => ({ id, name, engagement_id: "project-1", enabled: false, revision: 1, reporting_interval_seconds: 900 });
const api = vi.hoisted(() => ({
  baseUrl: "http://core.test/api/v1",
  storageDashboard: vi.fn(),
  listHarnesses: vi.fn(),
  createStorageSource: vi.fn(),
  rotateStorageSource: vi.fn(),
  revokeStorageSource: vi.fn(),
}));
const workspace = vi.hoisted(() => ({
  engagements: [{ id: "project-1", name: "Project" }],
  providers: [{ id: "provider-1", name: "Stub", enabled: true, models: ["model-1"], defaultModel: "model-1" }],
  previewMode: false,
}));
vi.mock("../state/WorkspaceContext", () => ({ useWorkspace: () => ({ ...workspace, api }) }));
vi.mock("../diagnostics", () => ({ logCaughtDiagnostic: vi.fn() }));

beforeEach(() => {
  vi.clearAllMocks();
  api.storageDashboard.mockResolvedValue({ sources: [source("nas", "NAS"), source("cloud", "Cloud")] });
  api.listHarnesses.mockResolvedValue([]);
  api.rotateStorageSource.mockImplementation(async (item: { id: string }) => ({ source: item, token: `synthetic-${item.id}` }));
  api.revokeStorageSource.mockResolvedValue({});
  api.createStorageSource.mockImplementation(async (body: { name: string }) => ({ source: source(body.name, body.name), token: `synthetic-${body.name}` }));
});

describe("storage source tokens", () => {
  it("keeps each source's one-time token, named, until it is dismissed or revoked", async () => {
    // The iPhone app's web view answers no to every browser dialog.
    vi.spyOn(window, "confirm").mockReturnValue(false);
    const user = userEvent.setup();
    render(<MemoryRouter><DialogProvider><StorageIntegrations /></DialogProvider></MemoryRouter>);
    const rotate = await screen.findAllByRole("button", { name: "Rotate token" });
    await user.click(rotate[0]);
    await screen.findByDisplayValue("synthetic-nas");
    await waitFor(() => expect(rotate[1]).toBeEnabled());
    await user.click(rotate[1]);
    const cloud = await screen.findByRole("status", { name: "Token for Cloud" });
    expect(within(cloud).getByLabelText("Source token")).toHaveValue("synthetic-cloud");
    const nas = screen.getByRole("status", { name: "Token for NAS" });
    expect(within(nas).getByLabelText("Source token")).toHaveValue("synthetic-nas");
    expect(within(nas).getByText("Save the token for NAS now · it is shown once")).toBeInTheDocument();

    await user.click(within(cloud).getByRole("button", { name: "Done" }));
    expect(screen.queryByRole("status", { name: "Token for Cloud" })).toBeNull();
    await user.click(screen.getAllByRole("button", { name: "Revoke" })[0]);
    await user.click(await screen.findByRole("button", { name: "Cancel" }));
    expect(api.revokeStorageSource).not.toHaveBeenCalled();
    await user.click(screen.getAllByRole("button", { name: "Revoke" })[0]);
    await user.click(await screen.findByRole("button", { name: "Revoke token" }));
    await waitFor(() => expect(screen.queryByRole("status", { name: "Token for NAS" })).toBeNull());
  });

  it("does not carry one source's callbacks into the next source", async () => {
    const user = userEvent.setup();
    render(<MemoryRouter><DialogProvider><StorageIntegrations /></DialogProvider></MemoryRouter>);
    const add = await screen.findByRole("button", { name: "Add disabled source" });
    await waitFor(() => expect(add).toBeEnabled());
    await user.type(screen.getByLabelText("Source name"), "First");
    await user.click(screen.getByText("Optional diagnostic and action callbacks"));
    await user.type(screen.getByLabelText("Callback origin"), "https://first.example.test");
    await user.type(screen.getByLabelText("Credential reference"), "env:FIRST_TOKEN");
    await user.click(add);
    await screen.findByRole("status", { name: "Token for First" });
    await waitFor(() => expect(add).toBeEnabled());
    await user.type(screen.getByLabelText("Source name"), "Second");
    await user.click(add);
    await screen.findByRole("status", { name: "Token for Second" });
    expect(api.createStorageSource.mock.calls[0][0]).toMatchObject({ callback_url: "https://first.example.test", callback_credential_ref: "env:FIRST_TOKEN" });
    expect(api.createStorageSource.mock.calls[1][0]).toMatchObject({ name: "Second", callback_url: null, callback_credential_ref: null });
  });
});
