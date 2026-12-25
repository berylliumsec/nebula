import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { ApiClient } from "../api/client";
import type { ElectronBrowserState } from "../api/electronDesktop";
import { ElectronBrowser } from "./ElectronBrowser";

vi.mock("./SecurityDashboard", () => ({ SecurityDashboard: () => null }));
afterEach(() => { delete window.nebulaDesktop; vi.unstubAllGlobals(); });

const state = (tab: Partial<ElectronBrowserState["tabs"][number]> = {}): ElectronBrowserState => ({
  projectId: "p", activeTabId: tab.id ?? "t",
  tabs: [{ id: "t", url: "https://a.example/", title: "A", loading: true, error: null, ...tab }],
});

async function browser() {
  vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
  let listener!: (next: ElectronBrowserState) => void;
  const navigate = vi.fn(async () => state({ url: "https://b.example/", loading: false }));
  window.nebulaDesktop = { kind: "electron", browser: {
    open: async () => state(), layout: async () => undefined, navigate,
    onState: (callback: typeof listener) => { listener = callback; return () => undefined; },
  } } as unknown as Window["nebulaDesktop"];
  const api = { request: async (path: string) => path.includes("/actions") ? []
    : path.includes("/control") ? { paused: true }
    : path.includes("approval") ? { allow_all: false, revision: 1 } : { session_id: "c" } } as unknown as ApiClient;
  render(<ElectronBrowser active api={api} projectId="p" />);
  const address = screen.getByRole("textbox", { name: "Browser address" });
  await waitFor(() => expect(address).toHaveValue("https://a.example/"));
  return { address, navigate, push: (next: ElectronBrowserState) => act(() => listener(next)) };
}

it("keeps the address being typed while the page loads, retitles or navigates", async () => {
  const { address, push } = await browser();
  fireEvent.change(address, { target: { value: "b.example/lo" } });
  push(state({ loading: false }));
  push(state({ loading: false, title: "(1) A" }));
  push(state({ loading: false, url: "https://a.example/next" }));
  expect(address).toHaveValue("b.example/lo");
});

it("shows where the page went when the address is not being edited", async () => {
  const { address, navigate, push } = await browser();
  push(state({ url: "https://a.example/next" }));
  expect(address).toHaveValue("https://a.example/next");
  fireEvent.change(address, { target: { value: "https://b.example" } });
  await act(async () => { fireEvent.submit(address.closest("form")!); });
  expect(navigate).toHaveBeenCalled();
  expect(address).toHaveValue("https://b.example/");
  push(state({ url: "https://b.example/redirected" }));
  expect(address).toHaveValue("https://b.example/redirected");
  fireEvent.change(address, { target: { value: "half typed" } });
  push(state({ id: "other", url: "https://c.example/" }));
  expect(address).toHaveValue("https://c.example/");
});
