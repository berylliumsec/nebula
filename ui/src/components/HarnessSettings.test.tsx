import {render, screen, waitFor, within} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import {MemoryRouter} from "react-router-dom";
import {afterEach, beforeEach, describe, expect, it, vi} from "vitest";
import {ApiError} from "../api/client";
import type {HarnessProfile, McpServerProfile} from "../api/types";
import {DialogProvider} from "./DialogSystem";
import {HarnessSettings} from "./HarnessSettings";

const profile: HarnessProfile = {
  id: "saved", name: "Local fixture", kind: "grok_acp", connectionMode: "spawn", transport: "stdio",
  executable: "/disposable/inert-fixture", authMode: "existing_session", models: ["fixture-model"],
  permissionMode: "managed",
  enabled: true, localOnly: true, permitsSensitiveData: false, autoShareToolResults: false, revision: 1,
  nativeCapabilities: {workspaceAccess: "none", shell: false, webSearch: false, webFetch: false, browser: false, computerUse: false, imageGeneration: false, skills: false, subagents: false},
};
const api = {listHarnesses: vi.fn(), listMcpServers: vi.fn(), createHarness: vi.fn(), updateHarness: vi.fn(), checkHarness: vi.fn(), testHarnessTurn: vi.fn(), importMcpServers: vi.fn(), createCredential: vi.fn(), deleteCredential: vi.fn(), mcpServerSchema: vi.fn(), updateMcpServer: vi.fn(), probeMcpServer: vi.fn(), deleteHarness: vi.fn(), deleteMcpServer: vi.fn()};
const refreshHarnesses = vi.fn(() => api.listHarnesses());
let selectedProjectId: string | undefined;
vi.mock("../state/WorkspaceContext", () => ({useWorkspace: () => ({api, coreState: "online", engagement: selectedProjectId ? {id: selectedProjectId} : undefined, previewMode: false, refreshHarnesses})}));
vi.mock("../diagnostics", async (importOriginal) => ({...await importOriginal<typeof import("../diagnostics")>(), logCaughtDiagnostic: vi.fn(), DiagnosticErrorNotice: ({error}: {error: string}) => <div role="alert">{error}</div>}));
afterEach(() => { selectedProjectId = undefined; });

describe("harness settings persistence boundaries", () => {
  beforeEach(() => {vi.resetAllMocks(); api.listMcpServers.mockResolvedValue([]);});
  for (const failure of ["health", "catalog"] as const) {
    it(`keeps a saved profile discoverable after ${failure} failure and retries without creating it again`, async () => {
      let saved = false;
      let fail = true;
      api.createHarness.mockImplementation(async () => {saved = true; return profile;});
      api.listHarnesses.mockImplementation(async () => {
        if (saved && failure === "catalog" && fail) throw new Error("Catalog unavailable");
        return saved ? [profile] : [];
      });
      api.checkHarness.mockImplementation(async () => {
        if (failure === "health" && fail) throw new Error("Health unavailable");
        return {healthy: true};
      });
      const user = userEvent.setup();
      render(<MemoryRouter><DialogProvider><HarnessSettings /></DialogProvider></MemoryRouter>);
      await user.click(screen.getByRole("button", {name: "Add Grok"}));
      const dialog = screen.getByRole("dialog");
      await user.type(within(dialog).getByRole("textbox", {name: "Name"}), profile.name);
      await user.type(within(dialog).getByRole("textbox", {name: "Absolute Grok executable path"}), profile.executable!);
      await user.click(within(dialog).getByRole("button", {name: "Save harness"}));
      await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
      expect(screen.getByRole("heading", {name: profile.name})).toBeVisible();
      expect(screen.getByRole("alert")).toHaveTextContent(/saved/i);
      fail = false;
      await user.click(screen.getByRole("button", {name: "Check"}));
      await waitFor(() => expect(screen.queryByRole("alert")).not.toBeInTheDocument());
      expect(api.createHarness).toHaveBeenCalledTimes(1);
      expect(api.checkHarness).toHaveBeenCalledTimes(2);
    });
  }
});

describe("Claude harness profiles", () => {
  beforeEach(() => {vi.resetAllMocks(); api.listMcpServers.mockResolvedValue([]);});

  it("creates a managed Claude profile with the default login and no CLI override", async () => {
    const claude: HarnessProfile = {...profile, id: "claude", name: "Claude fixture", kind: "claude_agent_sdk", executable: undefined};
    let saved = false;
    api.createHarness.mockImplementation(async () => {saved = true; return claude;});
    api.listHarnesses.mockImplementation(async () => saved ? [claude] : []);
    api.checkHarness.mockResolvedValue({healthy: true});
    const user = userEvent.setup();
    render(<MemoryRouter><DialogProvider><HarnessSettings /></DialogProvider></MemoryRouter>);
    await user.click(screen.getByRole("button", {name: "Add Claude"}));
    const dialog = screen.getByRole("dialog", {name: "Add Claude"});
    expect(within(dialog).getByRole("textbox", {name: "Account home folder"})).toHaveValue("");
    expect(dialog.querySelector("pre")).toBeNull();
    expect(within(dialog).getByRole("combobox", {name: "Harness permissions"})).toHaveValue("managed");
    expect(within(dialog).getByText("/login")).toBeVisible();
    await user.type(within(dialog).getByRole("textbox", {name: "Name"}), claude.name);
    await user.click(within(dialog).getByRole("button", {name: "Save harness"}));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(api.createHarness).toHaveBeenCalledWith(expect.objectContaining({
      kind: "claude_agent_sdk", connection_mode: "spawn", transport: "stdio", executable: null,
      home_directory: null, auth_mode: "existing_session", secret_ref: null, permission_mode: "managed",
      native_capabilities: expect.objectContaining({browser: false, computer_use: false, image_generation: false, shell: false}),
    }));
    expect(await screen.findByText("Claude Agent SDK")).toBeVisible();
    expect(screen.getByRole("heading", {name: claude.name})).toBeVisible();
  });

  it("saves a separate Claude account folder and shows its CLAUDE_CONFIG_DIR login command", async () => {
    const claude: HarnessProfile = {...profile, id: "claude-work", name: "Claude Work", kind: "claude_agent_sdk", executable: undefined, homeDirectory: "/accounts/claude work"};
    api.listHarnesses.mockResolvedValue([]);
    api.createHarness.mockResolvedValue(claude);
    api.checkHarness.mockResolvedValue({healthy: true});
    const user = userEvent.setup();
    render(<MemoryRouter><DialogProvider><HarnessSettings /></DialogProvider></MemoryRouter>);
    await user.click(screen.getByRole("button", {name: "Add Claude"}));
    const dialog = screen.getByRole("dialog", {name: "Add Claude"});
    await user.type(within(dialog).getByRole("textbox", {name: "Name"}), claude.name);
    await user.click(within(dialog).getByText("Account folder", {exact: true}));
    await user.type(within(dialog).getByRole("textbox", {name: "Account home folder"}), "/accounts/claude work");
    expect(within(dialog).getByRole("button", {name: "Browse folders"})).toBeVisible();
    expect(dialog).toHaveTextContent(/CLAUDE_CONFIG_DIR set to this folder/);
    expect(dialog.querySelector("pre")?.textContent).toBe("CLAUDE_CONFIG_DIR='/accounts/claude work' claude login");
    await user.click(within(dialog).getByRole("button", {name: "Save harness"}));
    await waitFor(() => expect(api.createHarness).toHaveBeenCalledWith(expect.objectContaining({
      kind: "claude_agent_sdk", connection_mode: "spawn", home_directory: "/accounts/claude work", name: "Claude Work",
    })));
  });
});

describe("shared harness catalog updates", () => {
  beforeEach(() => {
    vi.resetAllMocks();
    refreshHarnesses.mockImplementation(() => api.listHarnesses());
    api.listMcpServers.mockResolvedValue([]);
  });

  for (const enabled of [false, true]) {
    it(`refreshes downstream choices after ${enabled ? "disabling" : "enabling"} a harness`, async () => {
      let saved = {...profile, enabled};
      api.listHarnesses.mockImplementation(async () => [saved]);
      api.updateHarness.mockImplementation(async (_id, changes) => (saved = {...saved, ...changes, revision: saved.revision + 1}));
      render(<MemoryRouter><DialogProvider><HarnessSettings /></DialogProvider></MemoryRouter>);
      await userEvent.click(await screen.findByRole("button", {name: enabled ? "Disable" : "Enable"}));
      await screen.findByRole("button", {name: enabled ? "Enable" : "Disable"});
      expect(api.updateHarness).toHaveBeenCalledWith(profile.id, {enabled: !enabled}, profile.revision);
      expect(refreshHarnesses).toHaveBeenCalledTimes(2);
    });
  }

  it("refreshes downstream choices after editing and checking a saved harness", async () => {
    let saved = profile;
    api.listHarnesses.mockImplementation(async () => [saved]);
    api.updateHarness.mockImplementation(async (_id, changes) => (saved = {...saved, ...changes, revision: saved.revision + 1}));
    api.checkHarness.mockImplementation(async () => saved);
    render(<MemoryRouter><DialogProvider><HarnessSettings /></DialogProvider></MemoryRouter>);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", {name: `Edit ${profile.name}`}));
    const dialog = screen.getByRole("dialog");
    await user.clear(within(dialog).getByRole("textbox", {name: "Name"}));
    await user.type(within(dialog).getByRole("textbox", {name: "Name"}), "Renamed fixture");
    await user.click(within(dialog).getByRole("button", {name: "Save harness"}));
    await screen.findByRole("heading", {name: "Renamed fixture"});
    await waitFor(() => expect(refreshHarnesses).toHaveBeenCalledTimes(2));
    await user.click(screen.getByRole("button", {name: "Check"}));
    await waitFor(() => expect(refreshHarnesses).toHaveBeenCalledTimes(3));
    expect(api.updateHarness).toHaveBeenCalledTimes(1);
    expect(api.checkHarness).toHaveBeenCalledTimes(2);
  });
});

it("keeps Check free and makes provider usage explicit for Test turn", async () => {
  api.listHarnesses.mockResolvedValue([{...profile, authenticationState: "verified", sessionState: "unverified", turnState: "unverified"}]);
  api.testHarnessTurn.mockResolvedValue({healthy: true});
  render(<MemoryRouter><DialogProvider><HarnessSettings /></DialogProvider></MemoryRouter>);
  expect(await screen.findByText(/Sign-in: verified · Session: unverified · Model turn: unverified/)).toBeVisible();
  const test = screen.getByRole("button", {name: "Test turn"});
  expect(test).toHaveAttribute("title", expect.stringContaining("provider quota"));
  expect(api.testHarnessTurn).not.toHaveBeenCalled();
  await userEvent.click(test);
  await waitFor(() => expect(api.testHarnessTurn).toHaveBeenCalledWith(profile.id));
});

it("explains exhausted balance without offering an immediate turn retry", async () => {
  vi.clearAllMocks();
  api.listHarnesses.mockResolvedValue([{
    ...profile, authenticationState: "verified", turnState: "failed",
    lastTurnFailureReason: "quota_exhausted",
  }]);
  render(<MemoryRouter><DialogProvider><HarnessSettings /></DialogProvider></MemoryRouter>);
  expect(await screen.findByRole("alert")).toHaveTextContent(/Restore balance or wait for reset/);
  expect(screen.queryByRole("button", {name: "Retry turn"})).not.toBeInTheDocument();
  expect(api.testHarnessTurn).not.toHaveBeenCalled();
});

it("shows harnesses independently of a failed MCP catalog and retries in place", async () => {
  api.listHarnesses.mockResolvedValue([profile]);
  api.listMcpServers.mockRejectedValueOnce(new Error("MCP unavailable")).mockResolvedValue([]);
  render(<MemoryRouter><DialogProvider><HarnessSettings /></DialogProvider></MemoryRouter>);
  expect(await screen.findByRole("heading", {name: profile.name})).toBeVisible();
  await userEvent.click(await screen.findByRole("button", {name: "Retry catalogs"}));
  await waitFor(() => expect(screen.queryByRole("button", {name: "Retry catalogs"})).not.toBeInTheDocument());
  expect(screen.getByRole("heading", {name: profile.name})).toBeVisible();
});

it("shows harnesses while the MCP catalog is still pending", async () => {
  api.listHarnesses.mockResolvedValue([profile]);
  api.listMcpServers.mockReturnValue(new Promise(() => {}));
  render(<MemoryRouter><DialogProvider><HarnessSettings /></DialogProvider></MemoryRouter>);
  expect(await screen.findByRole("heading", {name: profile.name})).toBeVisible();
});

it("saves and displays unrestricted Claude permission mode", async () => {
  let saved: HarnessProfile | undefined;
  api.listHarnesses.mockImplementation(async () => saved ? [saved] : []);
  api.listMcpServers.mockResolvedValue([]);
  api.createHarness.mockImplementation(async (body: {permission_mode: HarnessProfile["permissionMode"]}) => (saved = {
    ...profile, id: "claude-unrestricted", name: "Claude unrestricted", kind: "claude_agent_sdk", executable: undefined, permissionMode: body.permission_mode,
  }));
  api.checkHarness.mockResolvedValue({healthy: true});
  render(<MemoryRouter><DialogProvider><HarnessSettings /></DialogProvider></MemoryRouter>);
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", {name: "Add Claude"}));
  const dialog = screen.getByRole("dialog", {name: "Add Claude"});
  await user.type(within(dialog).getByRole("textbox", {name: "Name"}), "Claude unrestricted");
  await user.selectOptions(within(dialog).getByRole("combobox", {name: "Harness permissions"}), "unrestricted");
  expect(dialog).toHaveTextContent(/Claude uses bypass permissions with its sandbox off/);
  await user.click(within(dialog).getByRole("button", {name: "Save harness"}));
  await waitFor(() => expect(api.createHarness).toHaveBeenCalledWith(expect.objectContaining({kind: "claude_agent_sdk", permission_mode: "unrestricted"})));
  expect(await screen.findByText("Unrestricted · Host mode only")).toBeVisible();
  await user.click(screen.getByRole("button", {name: "Edit Claude unrestricted"}));
  expect(within(screen.getByRole("dialog")).getByRole("combobox", {name: "Harness permissions"})).toHaveValue("unrestricted");
});

it("saves and displays routing all harness tool calls through Nebula", async () => {
  let saved: HarnessProfile | undefined;
  api.listHarnesses.mockImplementation(async () => saved ? [saved] : []);
  api.listMcpServers.mockResolvedValue([]);
  api.createHarness.mockImplementation(async (body: {tool_routing: HarnessProfile["toolRouting"]}) => (saved = {
    ...profile, id: "claude-routed", name: "Claude routed", kind: "claude_agent_sdk", executable: undefined, toolRouting: body.tool_routing,
  }));
  api.checkHarness.mockResolvedValue({healthy: true});
  render(<MemoryRouter><DialogProvider><HarnessSettings /></DialogProvider></MemoryRouter>);
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", {name: "Add Claude"}));
  const dialog = screen.getByRole("dialog", {name: "Add Claude"});
  expect(within(dialog).getByRole("combobox", {name: "Tool calls"})).toHaveValue("native");
  await user.type(within(dialog).getByRole("textbox", {name: "Name"}), "Claude routed");
  await user.selectOptions(within(dialog).getByRole("combobox", {name: "Tool calls"}), "nebula");
  expect(dialog).toHaveTextContent(/built-in tools are off/);
  await user.click(within(dialog).getByRole("button", {name: "Save harness"}));
  await waitFor(() => expect(api.createHarness).toHaveBeenCalledWith(expect.objectContaining({tool_routing: "nebula"})));
  expect(await screen.findByText("Routed through Nebula")).toBeVisible();
  await user.click(screen.getByRole("button", {name: "Edit Claude routed"}));
  expect(within(screen.getByRole("dialog")).getByRole("combobox", {name: "Tool calls"})).toHaveValue("nebula");
});

for (const vendor of ["Grok", "Codex"] as const) {
  it(`saves and displays unrestricted ${vendor} permission mode`, async () => {
    let saved: HarnessProfile | undefined;
    api.listHarnesses.mockImplementation(async () => saved ? [saved] : []);
    api.createHarness.mockImplementation(async (body: {permission_mode: HarnessProfile["permissionMode"]}) => (saved = {
      ...profile,
      name: `${vendor} unrestricted`,
      kind: vendor === "Grok" ? "grok_acp" : "codex_app_server",
      permissionMode: body.permission_mode,
    }));
    api.checkHarness.mockResolvedValue({healthy: true});
    render(<MemoryRouter><DialogProvider><HarnessSettings /></DialogProvider></MemoryRouter>);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", {name: `Add ${vendor}`}));
    const dialog = screen.getByRole("dialog");
    await user.type(within(dialog).getByRole("textbox", {name: "Name"}), `${vendor} unrestricted`);
    await user.type(within(dialog).getByRole("textbox", {name: vendor === "Grok" ? "Absolute Grok executable path" : "Absolute executable path"}), "/bin/true");
    await user.selectOptions(within(dialog).getByRole("combobox", {name: "Harness permissions"}), "unrestricted");
    expect(dialog).toHaveTextContent(/Requires Host mode and project authorization Allow all/);
    await user.click(within(dialog).getByRole("button", {name: "Save harness"}));
    await waitFor(() => expect(api.createHarness).toHaveBeenCalledWith(expect.objectContaining({permission_mode: "unrestricted"})));
    expect(await screen.findByText("Unrestricted · Host mode only")).toBeVisible();
    await user.click(screen.getByRole("button", {name: `Edit ${vendor} unrestricted`}));
    expect(within(screen.getByRole("dialog")).getByRole("combobox", {name: "Harness permissions"})).toHaveValue("unrestricted");
  });

  it(`saves a separate ${vendor} account home and shows its host login command`, async () => {
    api.listHarnesses.mockResolvedValue([]);
    api.listMcpServers.mockResolvedValue([]);
    api.createHarness.mockResolvedValue({...profile, homeDirectory: "/accounts/work account"});
    api.checkHarness.mockResolvedValue({healthy: true});
    render(<MemoryRouter><DialogProvider><HarnessSettings /></DialogProvider></MemoryRouter>);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", {name: `Add ${vendor}`}));
    const dialog = screen.getByRole("dialog");
    await user.type(within(dialog).getByRole("textbox", {name: "Name"}), `${vendor} Work`);
    await user.type(within(dialog).getByRole("textbox", {name: vendor === "Grok" ? "Absolute Grok executable path" : "Absolute executable path"}), "/bin/inert");
    await user.click(within(dialog).getByText("Account folder", {exact: true}));
    await user.type(within(dialog).getByRole("textbox", {name: "Account home folder"}), "/accounts/work account");
    expect(within(dialog).getByRole("button", {name: "Browse folders"})).toBeVisible();
    expect(dialog.querySelector("pre")?.textContent).toContain(`${vendor === "Grok" ? "GROK_HOME" : "CODEX_HOME"}='/accounts/work account'`);
    if (vendor === "Codex") expect(dialog.querySelector("pre")?.textContent).toContain('cli_auth_credentials_store="file"');
    await user.click(within(dialog).getByRole("button", {name: "Save harness"}));
    await waitFor(() => expect(api.createHarness).toHaveBeenCalledWith(expect.objectContaining({home_directory: "/accounts/work account", name: `${vendor} Work`})));
  });
}

const importedServer: McpServerProfile = {
  id: "mcp-burp", name: "burp", transport: "stdio", command: "/usr/bin/npx", arguments: ["-y", "burp-mcp"], authMode: "none",
  enabled: false, required: false, trustedStdio: false, defaultApproval: "risk_based", toolOverrides: {}, tools: [], revision: 1,
};

it("shows shared servers and only the selected project's Notebook grant", async () => {
  vi.resetAllMocks();
  selectedProjectId = "project-a";
  api.listHarnesses.mockResolvedValue([]);
  api.listMcpServers.mockResolvedValue([
    importedServer,
    {...importedServer, id: "notebook-a", name: "Notebook", projectId: "project-a", transport: "builtin", enabled: true, detail: "Notebook for A"},
    {...importedServer, id: "notebook-b", name: "Notebook", projectId: "project-b", transport: "builtin", enabled: true, detail: "Notebook for B"},
  ]);
  const view = render(<MemoryRouter><DialogProvider><HarnessSettings /></DialogProvider></MemoryRouter>);
  expect(await screen.findByText("Notebook for A")).toBeVisible();
  expect(screen.getByRole("heading", {name: "burp"})).toBeVisible();
  expect(screen.queryByText("Notebook for B")).not.toBeInTheDocument();
  expect(screen.getAllByRole("heading", {name: "Notebook"})).toHaveLength(1);

  selectedProjectId = "project-b";
  view.rerender(<MemoryRouter><DialogProvider><HarnessSettings /></DialogProvider></MemoryRouter>);
  expect(screen.getByText("Notebook for B")).toBeVisible();
  expect(screen.queryByText("Notebook for A")).not.toBeInTheDocument();
  expect(screen.getByRole("heading", {name: "burp"})).toBeVisible();
});

describe("MCP import entry points", () => {
  beforeEach(() => {vi.resetAllMocks(); api.listHarnesses.mockResolvedValue([]);});

  it("offers import from the empty state and the section heading", async () => {
    api.listMcpServers.mockResolvedValue([]);
    render(<MemoryRouter><DialogProvider><HarnessSettings /></DialogProvider></MemoryRouter>);
    await userEvent.click(await screen.findByRole("button", {name: "Import from file"}));
    expect(screen.getByRole("dialog", {name: "Import MCP servers"})).toBeVisible();
    await userEvent.click(screen.getByRole("button", {name: "Close import dialog"}));
    await userEvent.click(screen.getByRole("button", {name: "Import"}));
    expect(screen.getByRole("dialog", {name: "Import MCP servers"})).toBeVisible();
  });

  it("reloads the list from Core after import and names the next step", async () => {
    let imported = false;
    api.listMcpServers.mockImplementation(async () => imported ? [importedServer] : []);
    api.importMcpServers.mockImplementation(async ({dryRun}: {dryRun: boolean}) => {
      if (!dryRun) imported = true;
      return {dryRun, created: 1, updated: 0, unchanged: 0, replaced: 0, skipped: 0, invalid: 1, entries: [
        {sourceName: "burp", name: "burp", action: "create", transport: "stdio", command: "/usr/bin/npx", arguments: ["-y", "burp-mcp"], secrets: [], changes: [], enabled: false, defaultApproval: "risk_based", needsTrust: false, needsProbe: false, warnings: []},
        {sourceName: "recon", name: "recon", action: "invalid", arguments: [], secrets: [], changes: [], enabled: false, needsTrust: false, needsProbe: false, warnings: [], error: "not installed"},
      ]};
    });
    const user = userEvent.setup();
    render(<MemoryRouter><DialogProvider><HarnessSettings /></DialogProvider></MemoryRouter>);
    await user.click(await screen.findByRole("button", {name: "Import from file"}));
    const dialog = screen.getByRole("dialog");
    await user.click(within(dialog).getByRole("textbox", {name: "Configuration"}));
    await user.paste('{"mcpServers": {"burp": {"command": "npx"}, "recon": {"command": "recon-mcp"}}}');
    await user.click(within(dialog).getByRole("button", {name: "Preview"}));
    await user.click(await within(dialog).findByRole("button", {name: "Save 1 server"}));

    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(await screen.findByRole("heading", {name: "burp"})).toBeVisible();
    const notice = screen.getByText(/Saved 1 server from Pasted configuration \(1 added\)\. Review and probe the new ones, then enable them\./).closest(".surface-notice")!;
    expect(notice).toHaveTextContent("1 could not be imported: recon (not installed).");
    expect(api.probeMcpServer).not.toHaveBeenCalled();
    expect(screen.getByText("Local program · not trusted")).toBeVisible();
    expect(screen.getByText("Trust this local program in Edit before probing.")).toBeVisible();
    expect(screen.getByRole("button", {name: "Probe"})).toBeDisabled();
    expect(screen.getByRole("button", {name: "Enable"})).toBeDisabled();
    await user.click(within(notice as HTMLElement).getByRole("button", {name: "Dismiss import notice"}));
    expect(screen.queryByText(/Saved 1 server/)).not.toBeInTheDocument();
  });

  it("probes the servers an import enabled and reports any that fail", async () => {
    api.listMcpServers.mockResolvedValue([]);
    const entry = (name: string) => ({sourceName: name, name, action: "create", transport: "streamable_http", url: `https://${name}.example.test/mcp`, arguments: [], profileId: `mcp-${name}`, secrets: [], changes: [], enabled: true, defaultApproval: "ask", needsTrust: false, needsProbe: true, warnings: []});
    api.importMcpServers.mockImplementation(async ({dryRun}: {dryRun: boolean}) => ({dryRun, created: 2, updated: 0, unchanged: 0, replaced: 0, skipped: 0, invalid: 0, entries: [entry("intel"), entry("recon")]}));
    api.probeMcpServer.mockImplementation(async (id: string) => {
      if (id === "mcp-recon") throw new Error("connection refused");
      return importedServer;
    });
    const user = userEvent.setup();
    render(<MemoryRouter><DialogProvider><HarnessSettings /></DialogProvider></MemoryRouter>);
    await user.click(await screen.findByRole("button", {name: "Import from file"}));
    const dialog = screen.getByRole("dialog");
    await user.click(within(dialog).getByRole("textbox", {name: "Configuration"}));
    await user.paste('{"mcpServers": {"intel": {"url": "https://intel.example.test/mcp"}, "recon": {"url": "https://recon.example.test/mcp"}}}');
    await user.click(within(dialog).getByRole("button", {name: "Preview"}));
    await user.click(await within(dialog).findByRole("button", {name: "Save 2 servers"}));

    const notice = (await screen.findByText(/Probed 1 server\./)).closest(".surface-notice")!;
    expect(notice).toHaveTextContent("Saved 2 servers from Pasted configuration (2 added). Probed 1 server.");
    expect(notice).toHaveTextContent("recon could not be probed: connection refused. It stays enabled; probe it again from its card.");
    expect(api.probeMcpServer.mock.calls.map(([id]) => id).sort()).toEqual(["mcp-intel", "mcp-recon"]);
  });

  it("shows a failed probe beside the tools the server still offers", async () => {
    const tool = {name: "scan", description: "", readOnly: true, destructive: false, openWorld: false, approval: "ask"};
    api.listMcpServers.mockResolvedValue([{...importedServer, trustedStdio: true, enabled: true, tools: [tool], checkedAt: "2026-12-25T10:00:00Z", probeFailedAt: "2026-12-25T11:00:00Z", detail: "connection refused."}]);
    const {container} = render(<MemoryRouter><DialogProvider><HarnessSettings /></DialogProvider></MemoryRouter>);
    expect(await screen.findByText("Last probe failed: connection refused. The tools from the probe before it stay available.")).toBeVisible();
    expect(screen.getByText("scan")).toBeVisible();
    expect(container.querySelector("#mcp-settings .status-dot")).toHaveClass("warning");
  });

  it("asks trusted but unprobed servers to probe before enabling", async () => {
    api.listMcpServers.mockResolvedValue([{...importedServer, trustedStdio: true}]);
    render(<MemoryRouter><DialogProvider><HarnessSettings /></DialogProvider></MemoryRouter>);
    expect(await screen.findByText("Probe to list its tools, then enable.")).toBeVisible();
    expect(screen.getByRole("button", {name: "Probe"})).toBeEnabled();
  });
});

it("edits an MCP server without resetting its saved working directory", async () => {
  vi.resetAllMocks();
  api.listHarnesses.mockResolvedValue([]);
  api.listMcpServers.mockResolvedValue([importedServer]);
  api.updateMcpServer.mockResolvedValue({...importedServer, trustedStdio: true});
  const user = userEvent.setup();
  render(<MemoryRouter><DialogProvider><HarnessSettings /></DialogProvider></MemoryRouter>);
  await user.click(await screen.findByRole("button", {name: "Edit burp"}));
  const dialog = screen.getByRole("dialog", {name: "Edit MCP server"});
  await user.click(within(dialog).getByRole("checkbox", {name: /I trust this local program/}));
  await user.click(within(dialog).getByRole("button", {name: "Save MCP server"}));
  await waitFor(() => expect(api.updateMcpServer).toHaveBeenCalledTimes(1));
  const [, changes] = api.updateMcpServer.mock.calls[0];
  expect(changes).toMatchObject({trusted_stdio: true});
  expect(changes).not.toHaveProperty("cwd_policy");
});

it("saves a server description and shows it on the card", async () => {
  vi.resetAllMocks();
  api.listHarnesses.mockResolvedValue([]);
  const described = {...importedServer, description: "Burp Suite scanner for the staging web app."};
  api.listMcpServers.mockResolvedValueOnce([importedServer]).mockResolvedValue([described]);
  api.updateMcpServer.mockResolvedValue(described);
  const user = userEvent.setup();
  render(<MemoryRouter><DialogProvider><HarnessSettings /></DialogProvider></MemoryRouter>);
  await user.click(await screen.findByRole("button", {name: "Edit burp"}));
  const dialog = screen.getByRole("dialog", {name: "Edit MCP server"});
  const field = within(dialog).getByRole("textbox", {name: "Description"});
  expect(field).toHaveValue("");
  expect(field).toHaveAccessibleDescription(/Jev reads it when ranking servers/);
  await user.type(field, "  Burp Suite scanner for the staging web app.  ");
  expect(within(dialog).getByText("47/500")).toBeVisible();
  await user.click(within(dialog).getByRole("button", {name: "Save MCP server"}));
  await waitFor(() => expect(api.updateMcpServer).toHaveBeenCalledTimes(1));
  expect(api.updateMcpServer.mock.calls[0][1]).toMatchObject({description: "Burp Suite scanner for the staging web app."});
  expect(await screen.findByText("Burp Suite scanner for the staging web app.")).toBeVisible();
  await user.click(screen.getByRole("button", {name: "Edit burp"}));
  expect(within(screen.getByRole("dialog", {name: "Edit MCP server"})).getByRole("textbox", {name: "Description"})).toHaveValue("Burp Suite scanner for the staging web app.");
});

describe("harness settings destructive actions", () => {
  beforeEach(() => {
    vi.resetAllMocks();
    api.listHarnesses.mockResolvedValue([profile]);
    api.listMcpServers.mockResolvedValue([]);
    api.deleteHarness.mockResolvedValue(undefined);
  });

  it("asks before deleting a harness and deletes only after confirmation", async () => {
    const user = userEvent.setup();
    render(<MemoryRouter><DialogProvider><HarnessSettings /></DialogProvider></MemoryRouter>);
    const remove = await screen.findByRole("button", {name: "Delete Local fixture"});
    expect(remove).toHaveAttribute("title", "Delete harness");

    await user.click(remove);
    const cancelled = await screen.findByRole("dialog", {name: "Delete this harness?"});
    await user.click(within(cancelled).getByRole("button", {name: "Cancel"}));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(api.deleteHarness).not.toHaveBeenCalled();
    expect(screen.getByRole("heading", {name: profile.name})).toBeVisible();

    await user.click(screen.getByRole("button", {name: "Delete Local fixture"}));
    const confirmed = await screen.findByRole("dialog", {name: "Delete this harness?"});
    await user.click(within(confirmed).getByRole("button", {name: "Delete harness"}));
    await waitFor(() => expect(api.deleteHarness).toHaveBeenCalledWith(profile.id, profile.revision));
    expect(api.listHarnesses).toHaveBeenCalledTimes(2);
  });

  it("shows a refused delete beside the Grok card and offers a retry", async () => {
    api.deleteHarness.mockRejectedValueOnce(new Error("harnesses entity is still referenced by harness_sessions.harness_profile_id"));
    const user = userEvent.setup();
    render(<MemoryRouter><DialogProvider><HarnessSettings /></DialogProvider></MemoryRouter>);
    await user.click(await screen.findByRole("button", {name: "Delete Local fixture"}));
    await user.click(within(await screen.findByRole("dialog", {name: "Delete this harness?"})).getByRole("button", {name: "Delete harness"}));

    const card = screen.getByRole("heading", {name: profile.name}).closest("article")!;
    expect(await within(card).findByRole("alert")).toHaveTextContent("Saved conversations or missions still use this harness");
    expect(within(card).getByRole("button", {name: "Retry delete"})).toBeVisible();
    expect(within(card).getByRole("heading", {name: profile.name})).toBeVisible();
    await user.click(within(card).getByRole("button", {name: "Retry delete"}));
    expect(await screen.findByRole("dialog", {name: "Delete this harness?"})).toBeVisible();
  });
});

describe("MCP header credentials", () => {
  const saved = {"X-Custom-Key": "vault:custom", "X-Tenant": "vault:tenant"};
  const openEdit = async (headerSecretRefs: Record<string, string>) => {
    vi.resetAllMocks();
    const server = {...importedServer, name: "intel", transport: "streamable_http", command: undefined, arguments: [], url: "https://intel.example.test/mcp", authMode: "headers", headerSecretRefs} as McpServerProfile;
    api.listHarnesses.mockResolvedValue([]);
    api.listMcpServers.mockResolvedValue([server]);
    api.updateMcpServer.mockResolvedValue(server);
    api.createCredential.mockResolvedValue({reference: "vault:new"});
    const user = userEvent.setup();
    render(<MemoryRouter><DialogProvider><HarnessSettings /></DialogProvider></MemoryRouter>);
    await user.click(await screen.findByRole("button", {name: "Edit intel"}));
    const dialog = screen.getByRole("dialog", {name: "Edit MCP server"});
    return {user, dialog, save: async () => {
      await user.click(within(dialog).getByRole("button", {name: "Save MCP server"}));
      await waitFor(() => expect(api.updateMcpServer).toHaveBeenCalledTimes(1));
      return api.updateMcpServer.mock.calls[0][1] as Record<string, unknown>;
    }};
  };

  it("keeps the saved header name when its credential is replaced", async () => {
    const {user, dialog, save} = await openEdit({"X-Custom-Key": "vault:custom"});
    await user.type(within(dialog).getByLabelText("Replacement credential"), "synthetic");
    expect((await save()).header_secret_refs).toEqual({"X-Custom-Key": "vault:new"});
  });

  it("replaces only the named header of a server with several", async () => {
    const {user, dialog, save} = await openEdit(saved);
    expect(dialog).toHaveTextContent("Saved headers: X-Custom-Key, X-Tenant.");
    const name = within(dialog).getByLabelText("Header name");
    await user.clear(name);
    await user.type(name, "X-Tenant");
    await user.type(within(dialog).getByLabelText("Replacement credential"), "synthetic");
    expect((await save()).header_secret_refs).toEqual({"X-Custom-Key": "vault:custom", "X-Tenant": "vault:new"});
  });

  it("renames a header without a new credential", async () => {
    const {user, dialog, save} = await openEdit(saved);
    const name = within(dialog).getByLabelText("Header name");
    await user.clear(name);
    await user.type(name, "X-Renamed");
    expect((await save()).header_secret_refs).toEqual({"X-Renamed": "vault:custom", "X-Tenant": "vault:tenant"});
  });

  it("leaves saved headers alone when only another field changes", async () => {
    const {save} = await openEdit(saved);
    expect(await save()).not.toHaveProperty("header_secret_refs");
  });
});

describe("credentials of a save that did not succeed", () => {
  const server = {id: "remote", name: "Remote", description: "", transport: "streamable_http", url: "https://mcp.example.test", arguments: [], headerSecretRefs: {}, bearerSecretRef: "vault:old", authMode: "bearer", enabled: true, required: false, trustedStdio: false, defaultApproval: "risk_based", revision: 1, tools: [], state: "ready"} as unknown as McpServerProfile;
  beforeEach(() => {
    vi.resetAllMocks();
    api.listHarnesses.mockResolvedValue([{...profile, kind: "codex_app_server", authMode: "secret_ref", secretRef: "vault:old"}]);
    api.listMcpServers.mockResolvedValue([server]);
    api.createCredential.mockResolvedValue({reference: "vault:new"});
    api.deleteCredential.mockResolvedValue(undefined);
  });
  const refused = new ApiError("revision conflict", 409);
  const lost = new TypeError("Failed to fetch");

  it.each([
    ["MCP server", "Remote", refused, 1], ["MCP server", "Remote", lost, 0],
    ["harness", "Local fixture", refused, 1], ["harness", "Local fixture", lost, 0],
  ] as const)("%s: removes the new secret only when Core refused (%s, %s)", async (_kind, name, failure, deletes) => {
    api.updateMcpServer.mockRejectedValue(failure);
    api.updateHarness.mockRejectedValue(failure);
    const user = userEvent.setup();
    render(<MemoryRouter><DialogProvider><HarnessSettings /></DialogProvider></MemoryRouter>);
    await user.click(await screen.findByRole("button", {name: `Edit ${name}`}));
    const dialog = await screen.findByRole("dialog");
    await user.type(dialog.querySelector<HTMLInputElement>('input[type="password"]')!, "synthetic");
    await user.click(within(dialog).getByRole("button", {name: /^Save/}));
    expect((await screen.findAllByRole("alert"))[0]).toHaveTextContent(failure.message);
    expect(api.deleteCredential.mock.calls).toEqual(deletes ? [["vault:new"]] : []);
  });
});
