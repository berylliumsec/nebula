import { beforeEach, expect, it, vi } from "vitest";

const pages = vi.hoisted(() => [] as unknown[]);
const { Emitter } = vi.hoisted(() => ({
  Emitter: class {
    private listeners: Record<string, Array<(...args: unknown[]) => void>> = {};
    on(event: string, listener: (...args: unknown[]) => void) { (this.listeners[event] ??= []).push(listener); }
    emit(event: string, ...args: unknown[]) { this.listeners[event]?.forEach((listener) => listener(...args)); }
  },
}));
vi.mock("electron", () => {
  class Page extends Emitter {
    id = 1;
    getURL = () => "https://target.example.test/";
    getTitle = () => "Target";
    setWindowOpenHandler = () => {};
    canGoBack = () => true;
    canGoForward = () => true;
    goBack = () => this.start();
    goForward = () => this.start();
    reload = () => this.start();
    start(isMainFrame = true) { this.emit("did-start-navigation", { isMainFrame, isSameDocument: false }); }
  }
  return {
    dialog: {},
    session: { fromPartition: () => ({ setPermissionRequestHandler() {}, setPermissionCheckHandler() {}, on() {}, webRequest: { onBeforeRequest() {} } }) },
    WebContentsView: class { webContents = new Page(); constructor() { pages.push(this.webContents); } setVisible() {} },
  };
});
// @ts-expect-error Electron's main-process module is intentionally plain JavaScript.
import { BrowserHost } from "../../electron/browser-host.mjs";

type Page = InstanceType<typeof Emitter> & { start(isMainFrame?: boolean): void };
beforeEach(() => { pages.length = 0; });

async function failedTab() {
  const window = Object.assign(new Emitter(), {
    isDestroyed: () => false, webContents: { send: vi.fn() },
    getContentBounds: () => ({ x: 0, y: 0, width: 1, height: 1 }),
    contentView: { children: [], addChildView() {} },
  });
  const host = new BrowserHost(window, {});
  await host.open("project");
  const page = pages[0] as Page;
  const error = () => host.state().tabs[0].error as string | null;
  page.emit("did-fail-load", {}, -105, "ERR_NAME_NOT_RESOLVED", "https://target.example.test/", true);
  expect(error()).toBe("ERR_NAME_NOT_RESOLVED (-105)");
  return { host, page, error };
}

it.each(["reload", "back", "forward"])("clears a load error when %s starts a new navigation", async (action) => {
  const { host, error } = await failedTab();
  await host.command("project", null, action);
  expect(error()).toBeNull();
});

it("clears a load error for a followed link, not for a frame inside the page, and reports the next failure", async () => {
  const { page, error } = await failedTab();
  page.start(false);
  expect(error()).toBe("ERR_NAME_NOT_RESOLVED (-105)");
  page.start();
  expect(error()).toBeNull();
  page.emit("did-fail-load", {}, -102, "ERR_CONNECTION_REFUSED", "https://target.example.test/", true);
  expect(error()).toBe("ERR_CONNECTION_REFUSED (-102)");
});
