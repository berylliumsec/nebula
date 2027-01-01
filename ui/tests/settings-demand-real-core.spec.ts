import AxeBuilder from "@axe-core/playwright";
import {randomUUID} from "node:crypto";
import {readFile} from "node:fs/promises";
import {test, expect, request} from "@playwright/test";
import {keyedCoreRequests} from "./fixtures/core-harness";
import {pairRealCoreBrowser} from "./fixtures/operator-ui";
import {localNetworkIpv4, startRealCore, stopRealCore} from "./fixtures/real-core";
import {withOwnedCleanup} from "./fixtures/owned-cleanup";

test("Settings loads sections on demand", async ({page}) => {
  test.setTimeout(90_000);
  const core = await startRealCore({bindHost: "0.0.0.0", browserHost: localNetworkIpv4(), token: randomUUID()});
  await withOwnedCleanup(async () => {
    const api = await keyedCoreRequests(request).newContext({
      baseURL: core.origin, extraHTTPHeaders: {Authorization: `Bearer ${core.token}`},
    });
    try {
      const created = await api.post("/api/v1/engagements", {data: {name: "Settings fixture", status: "active", metadata: {}}});
      expect(created.ok()).toBeTruthy();
    } finally {
      await api.dispose();
    }
    const build = await (await page.request.get(core.origin + "/web-build.json")).json();
    expect(build).toEqual(JSON.parse(await readFile("dist/web-build.json", "utf8")));
    console.log(core.origin, build.commit, build.dirty);
    await pairRealCoreBrowser(page, core, "Settings browser");
    const requests: string[] = [];
    page.on("request", req => requests.push(new URL(req.url()).pathname));
    await page.goto(core.origin + "/settings");
    await expect(page.locator(".settings-page")).toBeVisible();
    const compact = await page.locator(".compact-settings-page").count();
    const controls = compact ? ".compact-settings" : ".settings-tabs";
    const scan = await new AxeBuilder({page}).include(controls).withRules(["button-name", "link-name"]).analyze();
    expect(scan.violations).toEqual([]);
    expect(requests.filter(path => /\/(skills\/catalog|butler\/goal-models|diagnostics\/files)$/.test(path))).toEqual([]);
    await expect(page.locator("#butler-goal-models-settings, #diagnostics-settings, #provider-settings")).toHaveCount(0);
    if (compact) {
      expect(requests).not.toContain("/api/v1/providers/discover-local");
      await page.getByRole("button", {name: /^Model providers/}).tap();
    } else {
      const advanced = page.getByRole("link", {name: "Advanced settings"});
      await page.route("**/skills/catalog?*", route => route.fulfill({
        status: 500, json: {detail: "Synthetic catalog failure"},
      }), {times: 1});
      await advanced.press("Enter");
      await expect(page.locator(".settings-skill-catalog").getByRole("alert")).toBeVisible();
      await page.getByRole("link", {name: "Setup", exact: true}).click();
      await expect(page.locator("#setup-settings")).toBeVisible();
      await advanced.press("Enter");
    }
    await expect(page.locator("#provider-settings")).toBeVisible();
    await expect(page.locator(".settings-skill-catalog")).toContainText("Project:", {timeout: 15_000});
    await expect(page.locator("#butler-goal-models-settings")).toHaveCount(0);
    if (compact) await page.getByRole("button", {name: "Close setting", exact: true}).click();
    await page.goto(core.origin + "/settings#butler-night-mode-settings");
    await expect(page.locator("#butler-night-mode-settings")).toBeVisible();
    await page.reload();
    await expect(page.locator("#butler-night-mode-settings")).toBeVisible();
    await expect(page.locator("#provider-settings")).toHaveCount(0);
  }, [{name: "Settings Core", dispose: () => stopRealCore(core)}]);
});
