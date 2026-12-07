import { describe, expect, it } from "vitest";
import { formatMcpToolLabel, isConnectedMcpServer, loadProjectMcpServers, mcpToolIdentity, mcpToolLabel } from "./mcpTools";
import type { McpServerProfile } from "./api/types";

describe("MCP tool identities", () => {
  it("splits a harness vendor name into its server and tool", () => {
    expect(mcpToolIdentity("mcp__design_system__get_design_context"))
      .toEqual({ server: "design_system", tool: "get_design_context" });
    expect(mcpToolLabel("mcp__design_system__get_design_context"))
      .toBe("design_system · get_design_context");
  });

  it("drops Core's profile digest, which names no server an operator knows", () => {
    expect(mcpToolIdentity("mcp.9a4c1f0b77de.create_issue")).toEqual({ tool: "create_issue" });
    expect(mcpToolLabel("mcp.9a4c1f0b77de.create_issue")).toBe("create_issue");
  });

  it("leaves tools that are not MCP calls alone", () => {
    expect(mcpToolLabel("run_command")).toBeUndefined();
    expect(mcpToolLabel("mcp.short.tool")).toBeUndefined();
    expect(mcpToolLabel(undefined)).toBeUndefined();
  });

  it("writes a server and tool the one way every surface shows them", () => {
    expect(formatMcpToolLabel("GitHub", "create_issue")).toBe("GitHub · create_issue");
    expect(formatMcpToolLabel(undefined, "create_issue")).toBe("create_issue");
  });

  it("treats a harness's own tool namespace as not connected", () => {
    expect(isConnectedMcpServer("claude")).toBe(false);
    expect(isConnectedMcpServer("nebula")).toBe(false);
    expect(isConnectedMcpServer("Codex")).toBe(false);
    expect(isConnectedMcpServer(undefined)).toBe(false);
    expect(isConnectedMcpServer("design_system")).toBe(true);
  });
});

describe("project MCP servers", () => {
  it("still lists shared servers when an idle project cannot report notebook status", async () => {
    const server = (id: string, extra: Partial<McpServerProfile> = {}) => ({id, name: id, enabled: true, ...extra}) as McpServerProfile;
    const api = {
      notebookStatus: () => Promise.reject(new Error("The project is idle.")),
      listMcpServers: () => Promise.resolve([
        server("macos_control"),
        server("disabled", {enabled: false}),
        server("notebook-a", {projectId: "project-a"}),
        server("notebook-b", {projectId: "project-b"}),
      ]),
    };
    expect((await loadProjectMcpServers(api, "project-a")).map(item => item.id)).toEqual(["macos_control", "notebook-a"]);
  });
});
