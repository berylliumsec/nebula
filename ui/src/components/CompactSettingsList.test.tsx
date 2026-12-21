import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ChromeProvider, type ChromeContextValue } from "../state/ChromeContext";
import { settingCatalog } from "../settingsCatalog";
import { CompactSettingsList, groupSettings, settingIcons } from "./CompactSettingsList";

function chrome(openSetting = vi.fn()): ChromeContextValue {
  return {
    activityOpen: false, paletteOpen: false, settingLensOpen: false, sidebarCollapsed: true, toolbarHost: null,
    openPalette: vi.fn(), openSetting, setActivityOpen: vi.fn(), setPaletteOpen: vi.fn(), setToolbarHost: vi.fn(),
    toggleActivity: vi.fn(), toggleSidebar: vi.fn(),
  };
}

describe("CompactSettingsList", () => {
  it("orders every catalog entry into setup-first groups", () => {
    const groups = groupSettings(settingCatalog);
    expect(groups[0].category).toBe("Setup");
    expect(groups.map((group) => group.category).slice(1, 3)).toEqual(["Models", "Automation"]);
    expect(groups.flatMap((group) => group.entries)).toHaveLength(settingCatalog.length);
  });

  it("gives every catalog entry its own row glyph", () => {
    expect(settingCatalog.filter((entry) => !settingIcons[entry.id]).map((entry) => entry.id)).toEqual([]);
  });

  it("finds shared skills by name and opens the skills section", () => {
    const openSetting = vi.fn();
    render(<ChromeProvider value={chrome(openSetting)}><CompactSettingsList /></ChromeProvider>);
    fireEvent.change(screen.getByRole("searchbox", { name: "Search settings" }), { target: { value: "skills" } });
    const group = screen.getByRole("region", { name: "Models" });
    fireEvent.click(within(group).getByRole("button", { name: /Shared skills/ }));
    expect(openSetting).toHaveBeenCalledWith(
      expect.objectContaining({ id: "settings.skills", target: "native-skill-settings" }),
      expect.any(HTMLElement),
    );
    expect(screen.queryByText(/No settings match/)).not.toBeInTheDocument();
  });

  it("filters by keyword and opens the focused setting", () => {
    const openSetting = vi.fn();
    render(<ChromeProvider value={chrome(openSetting)}><CompactSettingsList /></ChromeProvider>);
    fireEvent.change(screen.getByRole("searchbox", { name: "Search settings" }), { target: { value: "ssh" } });
    const group = screen.getByRole("region", { name: "Environments" });
    fireEvent.click(within(group).getByRole("button", { name: /Environments/ }));
    expect(openSetting).toHaveBeenCalledWith(expect.objectContaining({ id: "settings.ssh-environments" }), expect.any(HTMLElement));
    expect(screen.queryByRole("region", { name: "Models" })).not.toBeInTheDocument();
  });

  it("finds Butler's scheduled effort setting and opens its control", () => {
    const openSetting = vi.fn();
    render(<ChromeProvider value={chrome(openSetting)}><CompactSettingsList /></ChromeProvider>);
    fireEvent.change(screen.getByRole("searchbox", { name: "Search settings" }), { target: { value: "max" } });
    fireEvent.click(screen.getByRole("button", { name: /Butler model and effort/ }));
    expect(openSetting).toHaveBeenCalledWith(
      expect.objectContaining({ id: "settings.butler-effort", target: "butler-settings" }),
      expect.any(HTMLElement),
    );
  });

  it("finds Butler's check interval and opens its control", () => {
    const openSetting = vi.fn();
    render(<ChromeProvider value={chrome(openSetting)}><CompactSettingsList /></ChromeProvider>);
    fireEvent.change(screen.getByRole("searchbox", { name: "Search settings" }), { target: { value: "check frequency" } });
    fireEvent.click(screen.getByRole("button", { name: /Butler check interval/ }));
    expect(openSetting).toHaveBeenCalledWith(
      expect.objectContaining({ id: "settings.butler-check-interval", target: "butler-check-interval-settings" }),
      expect.any(HTMLElement),
    );
  });

  it("finds Butler night mode when the operator is going to bed", () => {
    const openSetting = vi.fn();
    render(<ChromeProvider value={chrome(openSetting)}><CompactSettingsList /></ChromeProvider>);
    fireEvent.change(screen.getByRole("searchbox", { name: "Search settings" }), { target: { value: "going to bed" } });
    fireEvent.click(screen.getByRole("button", { name: /Butler night mode/ }));
    expect(openSetting).toHaveBeenCalledWith(
      expect.objectContaining({ id: "settings.butler-night-mode", target: "butler-night-mode-settings" }),
      expect.any(HTMLElement),
    );
  });

  it("finds scheduled Butler oversight for idle goal budgets", () => {
    const openSetting = vi.fn();
    render(<ChromeProvider value={chrome(openSetting)}><CompactSettingsList /></ChromeProvider>);
    fireEvent.change(screen.getByRole("searchbox", { name: "Search settings" }), { target: { value: "goal budget" } });
    fireEvent.click(screen.getByRole("button", { name: /Butler scheduled activity/ }));
    expect(openSetting).toHaveBeenCalledWith(
      expect.objectContaining({ id: "settings.butler-activity", target: "butler-oversight" }),
      expect.any(HTMLElement),
    );
  });

  it("finds the Butler check-in conversation in Oversight", () => {
    const openSetting = vi.fn();
    render(<ChromeProvider value={chrome(openSetting)}><CompactSettingsList /></ChromeProvider>);
    fireEvent.change(screen.getByRole("searchbox", { name: "Search settings" }), { target: { value: "agent reply" } });
    fireEvent.click(screen.getByRole("button", { name: /Butler scheduled activity/ }));
    expect(openSetting).toHaveBeenCalledWith(
      expect.objectContaining({ id: "settings.butler-activity", target: "butler-oversight" }),
      expect.any(HTMLElement),
    );
  });

  it("offers the native connection sheet only inside the iPhone shell", () => {
    const userAgent = vi.spyOn(navigator, "userAgent", "get");
    userAgent.mockReturnValue("Mozilla/5.0 (iPhone) AppleWebKit/605.1.15 NebulaShell/1.0");
    try {
      render(<ChromeProvider value={chrome()}><CompactSettingsList /></ChromeProvider>);
      expect(screen.getByRole("link", { name: /App connection/ })).toHaveAttribute("href", "nebula://settings");
    } finally {
      userAgent.mockRestore();
    }
  });
});
