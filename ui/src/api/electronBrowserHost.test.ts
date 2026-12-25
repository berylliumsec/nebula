import { beforeEach, expect, it, vi } from "vitest";

const pages = vi.hoisted(() => [] as unknown[]);
const downloads = vi.hoisted(() => [] as Array<(event: unknown, item: unknown) => void>);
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
    openWindow?: (details: { url: string }) => unknown;
    setWindowOpenHandler = (handler: (details: { url: string }) => unknown) => { this.openWindow = handler; };
    loadURL = vi.fn(async () => undefined);
    canGoBack = () => true;
    canGoForward = () => true;
    goBack = () => this.start();
    goForward = () => this.start();
    reload = () => this.start();
    start(isMainFrame = true) { this.emit("did-start-navigation", { isMainFrame, isSameDocument: false }); }
  }
  return {
    dialog: {},
    session: { fromPartition: () => ({ setPermissionRequestHandler() {}, setPermissionCheckHandler() {}, on(event: string, listener: (event: unknown, item: unknown) => void) { if (event === "will-download") downloads.push(listener); }, webRequest: { onBeforeRequest() {} } }) },
    WebContentsView: class { webContents = new Page(); constructor() { pages.push(this.webContents); } setVisible() {} },
  };
});
// @ts-expect-error Electron's main-process module is intentionally plain JavaScript.
import { BrowserHost } from "../../electron/browser-host.mjs";

type Page = InstanceType<typeof Emitter> & { start(isMainFrame?: boolean): void; openWindow(details: { url: string }): unknown; loadURL: ReturnType<typeof vi.fn> };
beforeEach(() => { pages.length = 0; downloads.length = 0; });

async function openHost() {
  const window = Object.assign(new Emitter(), {
    isDestroyed: () => false, webContents: { send: vi.fn() },
    getContentBounds: () => ({ x: 0, y: 0, width: 1, height: 1 }),
    contentView: { children: [], addChildView() {} },
  });
  const host = new BrowserHost(window, {});
  await host.open("project");
  return { host, page: pages[0] as Page };
}

async function failedTab() {
  const { host, page } = await openHost();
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

const loadFailure = (code: string, errno: number) => Object.assign(new Error(`${code} (${errno}) loading 'https://target.example.test/'`), { code, errno });

it("does not report a load another navigation replaced, but reports a real failure", async () => {
  const { host, page } = await openHost();
  host.authorize = async (_project: string, url: string) => url;
  page.loadURL.mockRejectedValueOnce(loadFailure("ERR_ABORTED", -3));
  await expect(host.navigate("project", null, "https://target.example.test/")).resolves.toMatchObject({ projectId: "project" });
  page.loadURL.mockRejectedValueOnce(loadFailure("ERR_NAME_NOT_RESOLVED", -105));
  await expect(host.navigate("project", null, "https://target.example.test/")).rejects.toThrow("ERR_NAME_NOT_RESOLVED");
});

it("shows a pop-up refused by scope on the page that opened it, without a blank tab", async () => {
  const { host, page } = await openHost();
  const opener = host.state().activeTabId;
  host.authorize = async () => { throw new Error("Project scope refused this address."); };
  page.openWindow({ url: "https://other.example.test/" });
  await vi.waitFor(() => expect(host.state().tabs[0].error).toBe("Project scope refused this address."));
  expect(host.state()).toMatchObject({ activeTabId: opener, tabs: [{ id: opener }] });
  expect(host.state().tabs).toHaveLength(1);
});

it("opens an allowed pop-up in a new active tab after one scope check", async () => {
  const { host, page } = await openHost();
  host.authorize = vi.fn(async (_project: string, url: string) => url);
  page.openWindow({ url: "https://target.example.test/popup" });
  await vi.waitFor(() => expect(pages).toHaveLength(2));
  await vi.waitFor(() => expect((pages[1] as Page).loadURL).toHaveBeenCalledWith("https://target.example.test/popup"));
  expect(host.state().activeTabId).toBe(host.state().tabs[1].id);
  expect(host.authorize).toHaveBeenCalledTimes(1);
});

it("sets the save dialog while Electron still accepts it", async () => {
  await openHost();
  const item = { getFilename: () => "report.pdf", setSaveDialogOptions: vi.fn(), pause: vi.fn() };
  downloads[0]({}, item);
  expect(item.setSaveDialogOptions).toHaveBeenCalledWith({ defaultPath: "report.pdf", title: "Save browser download" });
  expect(item.pause).not.toHaveBeenCalled();
});
