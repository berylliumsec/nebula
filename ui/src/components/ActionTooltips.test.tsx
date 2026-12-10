import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ActionTooltips } from "./ActionTooltips";

afterEach(() => vi.useRealTimers());

describe("ActionTooltips", () => {
  it("explains an icon on hover, avoids duplicate native titles, and dismisses on Escape", () => {
    vi.useFakeTimers();
    render(<><button aria-label="Attach files" title="Attach files"><svg /></button><ActionTooltips /></>);
    const button = screen.getByRole("button");
    fireEvent.pointerOver(button, { pointerType: "mouse" });
    act(() => vi.advanceTimersByTime(200));
    expect(screen.getByRole("tooltip")).toHaveTextContent("Attach files");
    expect(button).toHaveAttribute("aria-describedby", screen.getByRole("tooltip").id);
    expect(button).not.toHaveAttribute("title");
    fireEvent.keyDown(button, { key: "Escape" });
    expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
    expect(button).toHaveAttribute("title", "Attach files");
    expect(button).not.toHaveAttribute("aria-describedby");
  });
  it("keeps visible action labels clear while honoring explicit help", () => {
    vi.useFakeTimers();
    render(<>
      <button aria-label="Add a reviewer to Any stage"><svg /> Add reviewer</button>
      <button title="Saves this review for the next goal">Save</button>
      <ActionTooltips />
    </>);
    fireEvent.pointerOver(screen.getByRole("button", {name: "Add a reviewer to Any stage"}));
    act(() => vi.advanceTimersByTime(250));
    expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
    fireEvent.focusIn(screen.getByRole("button", {name: "Save"}));
    expect(screen.getByRole("tooltip")).toHaveTextContent("Saves this review for the next goal");
  });

  it("supports keyboard focus and restores existing descriptions", () => {
    render(<><p id="help">Saved conversation</p><button aria-label="Results" aria-describedby="help"><svg /></button><ActionTooltips /></>);
    const button = screen.getByRole("button");
    fireEvent.focusIn(button);
    expect(screen.getByRole("tooltip")).toHaveTextContent("Results");
    fireEvent.focusOut(button);
    expect(button).toHaveAttribute("aria-describedby", "help");
    expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
  });
  it("covers disabled controls added by lazy screens and does not intercept input", () => {
    vi.useFakeTimers();
    const view = render(<ActionTooltips />);
    view.rerender(<><button disabled aria-label="New conversation"><svg /></button><ActionTooltips /></>);
    fireEvent.pointerOver(screen.getByRole("button"), { pointerType: "mouse" });
    act(() => vi.advanceTimersByTime(200));
    expect(screen.getByRole("tooltip")).toHaveTextContent("New conversation");
    fireEvent.pointerOut(screen.getByRole("button"));
    act(() => vi.advanceTimersByTime(120));
    expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
  });
  it("preserves title-only accessible names and stays visible when hovered", () => {
    vi.useFakeTimers();
    render(<><button title="Close panel"><svg /></button><ActionTooltips /></>);
    const button = screen.getByRole("button", { name: "Close panel" });
    fireEvent.pointerOver(button);
    act(() => vi.advanceTimersByTime(200));
    expect(screen.getByRole("button", { name: "Close panel" })).toBe(button);
    fireEvent.pointerOut(button);
    fireEvent.pointerOver(screen.getByRole("tooltip"));
    act(() => vi.advanceTimersByTime(150));
    expect(screen.getByRole("tooltip")).toHaveTextContent("Close panel");
    fireEvent.keyDown(button, { key: "Escape" });
    expect(button).toHaveAttribute("title", "Close panel");
    expect(button).not.toHaveAttribute("aria-label");
  });

  it("stays hidden after taps on touch-first devices but still explains keyboard focus", () => {
    const matchMedia = vi.fn((query: string) => ({ matches: query === "(hover: none)", media: query, addEventListener: vi.fn(), removeEventListener: vi.fn() }));
    vi.stubGlobal("matchMedia", matchMedia);
    try {
      render(<><button aria-label="Close more views"><svg /></button><ActionTooltips /></>);
      const button = screen.getByRole("button");
      fireEvent.pointerDown(button, { pointerType: "touch" });
      fireEvent.pointerOver(button, { pointerType: "mouse" });
      fireEvent.focusIn(button);
      expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
      fireEvent.focusOut(button);
      fireEvent.keyDown(document.body, { key: "Tab" });
      fireEvent.focusIn(button);
      expect(screen.getByRole("tooltip")).toHaveTextContent("Close more views");
    } finally {
      vi.unstubAllGlobals();
    }
  });
});
