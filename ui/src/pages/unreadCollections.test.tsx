import { render, screen } from "@testing-library/react";
import type { ReactElement } from "react";
import { MemoryRouter } from "react-router-dom";
import { expect, it, vi } from "vitest";
import { DialogProvider } from "../components/DialogSystem";
import { AgentsPage } from "./AgentsPage";
import { AssetsPage } from "./AssetsPage";
import { EvidencePage } from "./EvidencePage";
import { FindingsPage } from "./FindingsPage";
import { KnowledgePage } from "./KnowledgePage";
import { LibraryPage } from "./LibraryPage";
import { ReportsPage } from "./ReportsPage";

const { workspace } = vi.hoisted(() => ({ workspace: {
  approvals: [], assets: [], coreState: "online", engagement: { id: "project-1", name: "Scratch Project", status: "active" },
  evidence: [], findings: [], harnesses: [], knowledgeSources: [], libraryItems: [], observations: [], operatorProfiles: [], providers: [], reports: [],
  adoptConfirmedReport: vi.fn(), retryResource: vi.fn(async () => undefined),
  resourceStatus: {} as Record<string, { state: string }>,
} }));
vi.mock("../state/WorkspaceContext", () => ({
  useWorkspace: () => workspace, useWorkspaceEvents: () => [],
  useWorkspaceMissions: () => ({ run: undefined, runs: [], selectMission: vi.fn(), streamState: "closed" }),
}));
vi.mock("../state/WorkbenchDraftContext", () => ({ useWorkbenchDrafts: () => ({ clearFindingDraft: vi.fn(), requestNebulaDraft: vi.fn() }) }));
vi.mock("../state/ChromeContext", () => ({ useChrome: () => ({ setActivityOpen: vi.fn(), toolbarHost: null, trailingToolbarHost: null }) }));
vi.mock("../components/ResourceRelationsPanel", () => ({ ResourceRelationsPanel: () => null }));

it.each<[string, string, string, ReactElement]>([
  ["evidence", "evidence", "No evidence loaded", <EvidencePage />],
  ["findings", "findings", "No findings yet", <FindingsPage />],
  ["assets", "assets", "No assets have been recorded for this project.", <AssetsPage />],
  ["sources", "knowledge sources", "No knowledge sources loaded", <KnowledgePage />],
  ["library", "Library", "Your Library is empty", <LibraryPage />],
  ["activity", "missions", "No missions yet.", <AgentsPage embedded />],
  ["reports", "reports", "Create your first report", <ReportsPage />],
])("calls %s empty only once Core has answered", async (resource, name, empty, page) => {
  const show = (state: string) => {
    workspace.resourceStatus = { [resource]: { state } };
    return <MemoryRouter><DialogProvider>{page}</DialogProvider></MemoryRouter>;
  };
  const loading = render(show("loading"));
  expect(screen.getByRole("status", { name: `Loading ${name}` })).toBeVisible();
  expect(screen.queryByText(empty)).toBeNull();
  loading.unmount();
  const failed = render(show("failed"));
  expect(screen.getByText(`The ${name} could not be loaded.`)).toBeVisible();
  expect(screen.queryByText(empty)).toBeNull();
  failed.unmount();
  render(show("empty"));
  expect(screen.getByText(empty)).toBeVisible();
});
