import AxeBuilder from "@axe-core/playwright";
import {createHash} from "node:crypto";
import {mkdir, writeFile} from "node:fs/promises";
import path from "node:path";
import {expect, request, test as base, type APIRequestContext} from "@playwright/test";
import {keyedCoreRequests} from "./fixtures/core-harness";
import {clickTopBarAction, clickWorkbenchTab, pairRealCoreBrowser} from "./fixtures/operator-ui";
import {withOwnedCleanup} from "./fixtures/owned-cleanup";
import {localNetworkIpv4, startRealCore, stopRealCore, type RealCore} from "./fixtures/real-core";

const test = base.extend<{lan: {core: RealCore; api: APIRequestContext}}>({
  lan: async ({page}, use, testInfo) => {
    const core = await startRealCore({bindHost: "0.0.0.0", browserHost: localNetworkIpv4()});
    const api = await keyedCoreRequests(request).newContext({
      baseURL: `${core.origin}/api/v1/`, extraHTTPHeaders: {Authorization: `Bearer ${core.token}`},
    });
    await withOwnedCleanup(async () => {
      const build = await (await page.request.get(`${core.origin}/web-build.json`)).json() as {assets: Record<string, string>};
      const entry = Object.keys(build.assets).find(asset => asset.startsWith("assets/index-") && asset.endsWith(".js"))!;
      expect(entry).toBeTruthy();
      const sha256 = createHash("sha256").update(await (await page.request.get(`${core.origin}/${entry}`)).body()).digest("hex");
      expect(sha256).toBe(build.assets[entry]);
      await testInfo.attach("workbench-lan-build", {
        body: JSON.stringify({origin: core.origin, viewport: page.viewportSize(), entry, sha256}),
        contentType: "application/json",
      });
      await use({core, api});
    }, [
      {name: "API context", dispose: () => api.dispose()},
      {name: "Core process", dispose: () => stopRealCore(core)},
    ]);
  },
});

test.setTimeout(90_000);

test("notebook real Core fills its workbench and scrolls to the last cell", async ({page, isMobile, lan: {core, api}}) => {
  const workspace = path.join(core.dataDir, "notebook-scroll");
  await mkdir(workspace);
  const notebookPath = "scroll.ipynb";
  const cells = Array.from({length: 30}, (_, index) => ({
    id: `cell-${index}`, cell_type: "markdown", metadata: {}, source: `Fixture cell ${index + 1}`,
  }));
  await writeFile(path.join(workspace, notebookPath), JSON.stringify({nbformat: 4, nbformat_minor: 5, metadata: {}, cells}));
  const response = await api.post("engagements", {data: {name: "Notebook scrolling", workspace_path: workspace}});
  expect(response.ok(), await response.text()).toBe(true);
  const project = await response.json() as {id: string};
  await pairRealCoreBrowser(page, core, "Notebook scrolling browser");
  const lease = `engagements/${project.id}/view-leases/view-notebook-scroll-test`;
  const held = await api.put(lease, {data: {}});
  expect(held.ok(), await held.text()).toBe(true);
  await expect.poll(async () => {
    const file = await api.get(`engagements/${project.id}/notebooks/file?path=${notebookPath}`);
    return file.status();
  }, {timeout: 30_000}).toBe(200);
  await page.goto(`${core.origin}/projects/${project.id}/workbench?view=notebook&notebook=${notebookPath}`);
  const panel = page.getByRole("region", {name: "Project notebook"});
  const lastCell = panel.getByText("Fixture cell 30", {exact: true});
  await expect(lastCell).toBeAttached();
  const assertWidth = async () => {
    const gaps = await panel.evaluate(element => {
      const pane = element.closest(".session-layout")!;
      const workspace = element.closest(".session-workspace")!;
      const panelBox = element.getBoundingClientRect();
      const paneBox = pane.getBoundingClientRect();
      const style = getComputedStyle(workspace);
      return [
        panelBox.left - paneBox.left - parseFloat(style.paddingLeft),
        paneBox.right - panelBox.right - parseFloat(style.paddingRight),
      ];
    });
    for (const gap of gaps) expect.soft(Math.abs(gap)).toBeLessThanOrEqual(2);
  };
  const assertScroll = async () => {
    await expect(lastCell).not.toBeInViewport();
    await panel.focus();
    await page.keyboard.press("End");
    expect(await panel.evaluate(element => {
      const {outlineStyle, outlineOffset, outlineWidth} = getComputedStyle(element);
      return outlineStyle !== "none" && parseFloat(outlineWidth) > 0 && parseFloat(outlineOffset) <= 0;
    })).toBe(true);
    await expect(lastCell).toBeInViewport();
    await expect(panel.getByRole("button", {name: "Refresh notebook"})).toBeInViewport();
  };
  await assertWidth();
  if (isMobile) {
    await lastCell.scrollIntoViewIfNeeded();
    await expect(lastCell).toBeInViewport();
  } else {
    await panel.hover();
    await page.mouse.wheel(0, 300);
    await expect.poll(() => panel.evaluate(element => element.scrollTop)).toBeGreaterThan(0);
    await assertScroll();
    await page.keyboard.press("Home");
    await expect.poll(() => panel.evaluate(element => element.scrollTop)).toBe(0);
  }
  await clickTopBarAction(page, "Enter focus mode");
  await expect(page.getByRole("button", {name: "Exit focus mode"})).toBeFocused();
  await assertWidth();
  await assertScroll();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  expect((await new AxeBuilder({page}).include(".notebook-panel").exclude(".notebook-cell").analyze()).violations).toEqual([]);
  await api.delete(lease);
});

test("mission toolbar offers Automate task only in Mission controls", async ({page, isMobile, lan: {core, api}}) => {
  test.skip(isMobile, "The toolbar shortcut was a desktop control.");
  const response = await api.post("engagements", {data: {name: "Mission controls"}});
  expect(response.ok(), await response.text()).toBe(true);
  const project = await response.json() as {id: string};
  await pairRealCoreBrowser(page, core, "Mission toolbar browser");
  await page.goto(`${core.origin}/projects/${project.id}/workbench?view=missions`);
  await clickWorkbenchTab(page, "Autonomous missions");
  const controls = page.getByRole("region", {name: "Mission controls"});
  await expect(controls.getByRole("button", {name: "Automate task"})).toBeVisible();
  const toolbar = page.getByRole("toolbar", {name: "Workbench controls", includeHidden: true});
  await expect(toolbar.getByRole("button", {name: "Automate task", includeHidden: true})).toHaveCount(0);
});
