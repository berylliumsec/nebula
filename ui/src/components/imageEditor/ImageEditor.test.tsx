import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ImageEditor, calculateImageEditorFitZoom } from "./ImageEditor";

describe("calculateImageEditorFitZoom", () => {
  it("fits a tall terminal capture below ten percent", () => {
    const zoom = calculateImageEditorFitZoom(2_387, 16_384, 1_846, 940);

    expect(zoom).toBeCloseTo(940 / 16_384);
    expect(zoom).toBeLessThan(0.1);
    expect(16_384 * zoom).toBeLessThanOrEqual(940);
  });

  it("does not enlarge an image that already fits", () => {
    expect(calculateImageEditorFitZoom(800, 600, 1_600, 900)).toBe(1);
  });

  it("honors the available space even below the manual zoom floor", () => {
    expect(calculateImageEditorFitZoom(16_384, 16_384, 1, 1)).toBe(1 / 16_384);
  });
});

describe("ImageEditor", () => {
  afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

  it("says the edit limit is reached and keeps the editor open", async () => {
    const user = userEvent.setup();
    const context = new Proxy({}, { get: () => () => undefined, set: () => true });
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(context as never);
    HTMLCanvasElement.prototype.setPointerCapture = vi.fn();
    URL.createObjectURL = vi.fn(() => "blob:image");
    URL.revokeObjectURL = vi.fn();
    vi.stubGlobal("Image", class { onload?: () => void; naturalWidth = 100; naturalHeight = 100; set src(_: string) { queueMicrotask(() => this.onload?.()); } });
    // A 100 x 100 PNG header.
    const bytes = new Uint8Array(24);
    bytes.set([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);
    bytes.set([0x49, 0x48, 0x44, 0x52], 12);
    bytes[19] = 100;
    bytes[23] = 100;
    const source = new Blob([bytes], { type: "image/png" });
    source.arrayBuffer ??= async () => bytes.buffer;
    render(<ImageEditor source={source} maxOperations={1} initialOperations={[{ id: "one", type: "text", at: { x: 1, y: 1 }, text: "a", color: "#ff0000", fontSize: 12 }]} onSave={vi.fn()} />);
    await user.click(await screen.findByRole("button", { name: "Text" }));
    await user.type(screen.getByPlaceholderText(/Enter text/), "hi");
    fireEvent.pointerDown(screen.getByRole("img"), { button: 0, clientX: 5, clientY: 5 });
    expect(screen.getByText("An image edit is limited to 1 operations.")).toBeVisible();
    expect(screen.getByRole("img")).toBeVisible();
  });
});
