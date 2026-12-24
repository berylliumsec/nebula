import { describe, expect, it } from "vitest";
import { assistantDestinations, assistantDestinationPath, destinationToOpen } from "./assistantDestinations";

describe("assistant app destinations", () => {
  it("opens All projects from the operator's wording without a model turn", () => {
    expect(destinationToOpen("show me my projects")?.id).toBe("projects");
    expect(destinationToOpen("open all projects")?.id).toBe("projects");
    expect(destinationToOpen("open project folder on Nebula host")?.id).toBe("projects");
    expect(destinationToOpen("open Workbench")?.id).toBe("chat");
    expect(destinationToOpen("show Butler conversations")?.id).toBe("chat");
    expect(destinationToOpen("show archived Butler chats")?.id).toBe("chat");
    expect(destinationToOpen("open pinned chats")?.id).toBe("chat");
    expect(destinationToOpen("show flagged chats")?.id).toBe("chat");
    expect(destinationToOpen("open bulk chat actions")?.id).toBe("chat");
    expect(destinationToOpen("open select conversations")?.id).toBe("chat");
    expect(destinationToOpen("open goal resume instruction")?.id).toBe("chat");
    expect(destinationToOpen("open goal closure review")?.id).toBe("chat");
    expect(destinationToOpen("open add supervisor note")?.id).toBe("chat");
    expect(destinationToOpen("open goal supervisor notes")?.id).toBe("chat");
    expect(destinationToOpen("open edit blocked reason")?.id).toBe("chat");
    expect(destinationToOpen("open edit supervisor note")?.id).toBe("chat");
    expect(destinationToOpen("open archived supervisor notes")?.id).toBe("chat");
    expect(destinationToOpen("open switch chat provider")?.id).toBe("chat");
    expect(destinationToOpen("open check-in history")?.id).toBe("project-work");
    expect(destinationToOpen("open notebook file index")?.id).toBe("notebook");
    expect(destinationToOpen("open delete report")?.id).toBe("reports");
    expect(destinationToOpen("open transform report note")?.id).toBe("reports");
    expect(destinationToOpen("open Knowledge")?.id).toBe("sources");
    expect(destinationToOpen("show storage devices")?.id).toBe("storage");
    expect(destinationToOpen("open Butler mode")?.path).toBe("/butler");
    expect(destinationToOpen("open project notes in Butler")?.path).toBe("/butler?section=notes");
    expect(destinationToOpen("show the status board")?.id).toBe("butler-mode");
    expect(destinationToOpen("show Butler threads")?.id).toBe("butler-threads");
    expect(destinationToOpen("How do projects work?")).toBeUndefined();
  });

  it("resolves every listed route with the selected project and preserves encoded IDs", () => {
    expect(assistantDestinations).toHaveLength(29);
    expect(destinationToOpen("open Butler scheduled activity")?.path).toBe("/settings#butler-oversight");
    expect(new Set(assistantDestinations.map((entry) => entry.id)).size).toBe(assistantDestinations.length);
    for (const destination of assistantDestinations) {
      expect(destinationToOpen(`open ${destination.label}`)?.id, destination.id).toBe(destination.id);
      const path = assistantDestinationPath(destination, "project / one");
      expect(path?.startsWith("/"), destination.id).toBe(true);
      expect(path).not.toContain("{project_id}");
      if (destination.path.includes("{project_id}")) {
        expect(path).toContain("/projects/project%20%2F%20one");
        expect(assistantDestinationPath(destination)).toBeUndefined();
      }
    }
  });
});
