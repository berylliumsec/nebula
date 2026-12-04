import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import { expect, test } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";

test("workspace editor browses, searches, saves, compares conflicts, and opens binary details", async ({ page, request }, info) => {
  const localOrigin = `http://127.0.0.1:${new URL(String(info.project.use.baseURL)).port}`;
  const headers = { Authorization: "Bearer model-test-token" };
  const file = "ui/src/workspace.ts";
  const base = "export const workspaceMarker = 'base';\n";
  const workspace = `${localOrigin}/api/v1/engagements/workspace-editor/workspace`;
  const put = (text: string) => request.put(`${workspace}/file?path=${encodeURIComponent(file)}&overwrite=true`, { headers: { ...headers, "Content-Type": "application/octet-stream" }, data: text });
  expect((await put(base)).ok()).toBe(true);
  const build = await (await request.get("/web-build.json")).json();
  expect(build).toMatchObject({ schema: "nebula.web-build/v1", commit: expect.stringMatching(/^[a-f0-9]{40}$/) });
  const cssPath = Object.keys(build.assets).find((asset) => /^assets\/index-.*\.css$/.test(asset));
  expect(cssPath).toBeTruthy();
  const actualCss = await (await request.get(`/${cssPath}`)).body();
  expect(createHash("sha256").update(actualCss).digest("hex")).toBe(build.assets[cssPath!]);
  expect(actualCss.toString()).toContain(".code-phone-navigation");

  const pairing = await request.post(`${localOrigin}/api/v1/auth/pairings`, { headers, data: { name: info.project.name } });
  expect(pairing.ok()).toBe(true);
  const pair = await pairing.json();
  await page.goto(`/#pair=${encodeURIComponent(pair.secret)}&code=${encodeURIComponent(pair.confirmation_code)}`);
  await page.getByLabel("Device name").fill(info.project.name);
  await page.getByRole("button", { name: "Pair device", exact: true }).click();
  await expect(page.getByRole("button", { name: /Nebula Core (ready|degraded)/ })).toBeVisible({ timeout: 20000 });
  const route = "/projects/workspace-editor/workbench?view=code&session=workspace-editor-chat";
  await page.goto(route);

  const panel = page.locator(".code-editor-panel");
  const tree = panel.getByRole("tree", { name: "Workspace file tree" });
  const fileItem = tree.getByRole("treeitem", { name: "workspace.ts", exact: true });
  const nav = panel.getByRole("navigation", { name: "Code workspace views" });
  const editor = panel.getByRole("textbox", { name: "Code editor", exact: true });
  const openSearch = async () => {
    const phoneSearch = panel.getByRole("button", { name: "Search files and contents" });
    if (await nav.isVisible() && !await phoneSearch.isVisible()) await nav.getByRole("button", { name: "Files" }).click();
    const trigger = await phoneSearch.isVisible() ? phoneSearch : panel.getByRole("button", { name: "Search editor files and folders" });
    if (info.project.use.hasTouch) expect((await trigger.boundingBox())!.height).toBeGreaterThanOrEqual(44);
    await trigger.click();
    return trigger;
  };

  await expect(tree.getByRole("treeitem", { name: "ui", exact: true })).toBeVisible();
  await expect(tree.getByRole("treeitem", { name: "__pycache__" })).toHaveCount(0);
  await panel.getByRole("button", { name: "Show generated files" }).click();
  await expect(tree.getByRole("treeitem", { name: "__pycache__" })).toBeVisible();
  await panel.getByRole("button", { name: "Hide generated files" }).click();
  const ui = tree.getByRole("treeitem", { name: "ui", exact: true });
  if (info.project.use.hasTouch) {
    expect((await ui.boundingBox())!.height).toBeGreaterThanOrEqual(44);
    await ui.tap();
    await tree.getByRole("treeitem", { name: "src", exact: true }).tap();
  } else {
    await ui.focus();
    await ui.press("ArrowRight");
    const src = tree.getByRole("treeitem", { name: "src", exact: true });
    await expect(src).toBeVisible();
    await ui.press("ArrowRight");
    await expect(src).toBeFocused();
    await src.press("ArrowRight");
  }
  await fileItem.click();
  await expect(editor).toHaveText(base.trim());
  await expect.poll(async () => (await panel.locator(".code-editor-surfaces").boundingBox())?.height ?? 0).toBeGreaterThan(110);
  if (await nav.isVisible()) {
    const outer = (await panel.boundingBox())!;
    const bottomBar = (await nav.boundingBox())!;
    expect(Math.abs(outer.y + outer.height - bottomBar.y - bottomBar.height)).toBeLessThanOrEqual(8);
  }
  expect((await new AxeBuilder({ page }).include(".code-editor-panel").analyze()).violations).toEqual([]);
  await panel.screenshot({ path: info.outputPath("editor.png") });

  let trigger = await openSearch();
  const search = page.getByRole("dialog", { name: "Search workspace" });
  await expect(search).toBeVisible();
  if (!info.project.use.hasTouch) {
    await page.keyboard.press("Escape");
    await expect(trigger).toBeFocused();
    trigger = await openSearch();
  }
  await search.getByRole("button", { name: "Contents" }).click();
  await search.getByRole("combobox", { name: "Search workspace text" }).fill("workspaceMarker");
  const match = search.getByRole("option", { name: /workspace\.ts.*line 1/ });
  await expect(match).toBeVisible();
  if (info.project.use.hasTouch) await match.tap();
  else await search.getByRole("combobox", { name: "Search workspace text" }).press("Enter");
  await expect(editor).toBeVisible();

  const edit = async (text: string) => {
    await editor.press("Meta+A");
    await editor.press("Control+A");
    await page.keyboard.insertText(text);
    await expect(editor).toContainText(text);
  };
  await edit("export const workspaceMarker = 'saved';");
  const save = panel.getByRole("button", { name: "Save", exact: true });
  await expect(panel.getByText("Unsaved draft", { exact: true })).toBeVisible();
  const writeUrl = "**/workspace/file?*";
  const failOnce = async (route: import("@playwright/test").Route) => {
    if (route.request().method() !== "PUT") { await route.continue(); return; }
    await route.fulfill({ status: 502, contentType: "application/json", body: JSON.stringify({ detail: "Fixture save interrupted" }) });
  };
  await page.route(writeUrl, failOnce, { times: 1 });
  await save.click();
  await expect(panel.getByText("Fixture save interrupted")).toBeVisible();
  await expect(editor).toContainText("'saved'");
  await panel.getByRole("button", { name: "Retry save" }).click();
  await expect(panel.getByText("Saved to workspace")).toBeVisible();
  const downloaded = await request.get(`${workspace}/download?path=${encodeURIComponent(file)}`, { headers });
  expect(await downloaded.text()).toContain("'saved'");

  await edit("export const workspaceMarker = 'local draft';");
  expect((await put("export const workspaceMarker = 'disk version';\n")).ok()).toBe(true);
  await save.click();
  await expect(panel.getByText("Newer workspace version detected")).toBeVisible();
  await panel.getByRole("button", { name: "Compare versions" }).click();
  const conflict = page.getByRole("dialog", { name: "Compare draft with disk" });
  await expect(conflict).toContainText("'local draft'");
  await expect(conflict).toContainText("'disk version'");
  await conflict.getByRole("button", { name: "Return to draft" }).click();
  await expect(editor).toContainText("'local draft'");
  await panel.getByRole("button", { name: "Reload saved version" }).click();
  await page.getByRole("button", { name: "Reload file", exact: true }).click();
  await expect(editor).toContainText("'disk version'");

  if (await nav.isVisible()) await nav.getByRole("button", { name: "Changes" }).click();
  else await panel.getByRole("tab", { name: "Changes" }).click();
  const changes = panel.getByRole("region", { name: "Workspace changes" });
  await expect(changes).toBeVisible();
  await changes.getByRole("button", { name: /^workspace\.ts / }).click();
  await expect(changes.getByLabel("Diff contents")).toContainText("'disk version'");
  if (!await nav.isVisible()) {
    await changes.getByRole("button", { name: "Side by side" }).click();
    await expect(changes.getByRole("button", { name: "Side by side" })).toHaveAttribute("aria-pressed", "true");
  }
  await changes.getByRole("button", { name: "Open at change" }).click();
  await expect(editor).toContainText("'disk version'");

  if (await nav.isVisible()) await nav.getByRole("button", { name: "Files" }).click();
  await panel.getByRole("button", { name: "Show generated files" }).click();
  for (const directory of [".agents", "hooks", "rule-guard-stop"]) {
    await tree.getByRole("treeitem", { name: directory, exact: true }).click();
  }
  await tree.getByRole("treeitem", { name: "__pycache__", exact: true }).and(tree.getByTitle(".agents/hooks/rule-guard-stop/__pycache__", { exact: true })).click();
  await tree.getByRole("treeitem", { name: "run.cpython-311.pyc" }).click();
  const manager = page.locator(".workspace-browser");
  await expect(manager.getByRole("heading", { name: "Manage files" })).toBeVisible();
  const details = manager.getByRole("region", { name: "File details" });
  await expect(details).toContainText("Compiled Python bytecode");
  if (!info.project.use.hasTouch) {
    const path = manager.getByRole("navigation", { name: "Workspace path" });
    await expect(path).toContainText("__pycache__");
    await path.getByLabel("Show parent folders").click();
    await expect(path.getByRole("button", { name: ".agents/hooks", exact: true })).toBeVisible();
    await path.getByLabel("Show parent folders").click();
  }
  await expect(details.getByRole("button", { name: "Copy path" })).toBeVisible();
  const downloadEvent = page.waitForEvent("download");
  await details.getByRole("button", { name: "Download" }).click();
  const binary = await downloadEvent;
  expect(binary.suggestedFilename()).toBe("run.cpython-311.pyc");
  expect(await readFile((await binary.path())!)).toEqual(Buffer.from("\0sample compiled file\0"));
  await page.reload();
  await expect(details).toContainText("Compiled Python bytecode");
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  expect((await new AxeBuilder({ page }).include(".workspace-browser").analyze()).violations).toEqual([]);
  await manager.screenshot({ path: info.outputPath("file-manager.png") });
  await manager.getByRole("button", { name: "Back to editor", exact: true }).click();
  await expect(editor).toContainText("'disk version'");
  await expect(panel.getByRole("navigation", { name: "Active file path" })).toContainText("src");

  if (info.project.name === "model-desktop") {
    await page.goto("/butler?section=code&tab=board");
    await page.locator(".code-editor-panel").getByRole("button", { name: "Manage files", exact: true }).click();
    await expect(manager.getByRole("heading", { name: "Manage files" })).toBeVisible();
    await manager.getByRole("button", { name: "Back to editor" }).click();
    await expect(page.getByRole("complementary", { name: "Who changed this file" })).toBeVisible();
  }
});
