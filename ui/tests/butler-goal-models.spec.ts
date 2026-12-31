import { createHash } from "node:crypto";
import { spawn, spawnSync, type ChildProcessWithoutNullStreams } from "node:child_process";
import { existsSync } from "node:fs";
import { mkdtemp } from "node:fs/promises";
import { networkInterfaces, tmpdir } from "node:os";
import path from "node:path";
import { expect, request as playwrightRequest, test, type Page } from "@playwright/test";
import { coreMutation, removeCoreData, waitForCoreApi } from "./fixtures/core-api";
import { removeCoreSockets, stopCoreWorkers } from "./fixtures/core-harness";
import { withOwnedCleanup } from "./fixtures/owned-cleanup";

/*
 * Butler goal models on a production-built LAN Core: Settings lists the Work
 * stage labels projects use, offers the configured providers' models, saves a
 * model for a stage through Core with its revision, shows that it applies at
 * Butler's next check-in, lists a second model for the stage in order, picks
 * bulk and deep subagent tiers and the bulk check-in, and the saved rows
 * survive a reload.
 */

interface TestCore {
  process: ChildProcessWithoutNullStreams;
  dataDir: string;
  origin: string;
  token: string;
}

const repository = path.resolve(import.meta.dirname, "../..");
const commonGitDir = spawnSync("git", ["-C", repository, "rev-parse", "--path-format=absolute", "--git-common-dir"], { encoding: "utf8" }).stdout.trim();

function localNetworkIpv4(): string {
  for (const addresses of Object.values(networkInterfaces())) {
    for (const address of addresses ?? []) {
      if (address.family === "IPv4" && !address.internal) return address.address;
    }
  }
  throw new Error("A non-loopback IPv4 address is required for LAN acceptance.");
}

async function startCore(): Promise<TestCore> {
  const candidates = [
    process.env.NEBULA_TEST_CORE_BIN,
    process.env.NEBULA_CORE_BINARY,
    path.join(repository, ".venv/bin/nebula-core"),
    commonGitDir ? path.join(path.dirname(commonGitDir), ".venv/bin/nebula-core") : undefined,
  ].filter((value): value is string => Boolean(value));
  const binary = candidates.find(existsSync);
  if (!binary) throw new Error("No Nebula Core test binary is available.");
  const dataDir = await mkdtemp(path.join(tmpdir(), "nebula-goal-models-core-"));
  const token = "goal-models-test-administration-token";
  const child = spawn(binary, [
    "serve", "--host", "0.0.0.0", "--port", "0", "--token", token,
    "--allow-remote", "--allow-insecure-device-pairing", "--allow-browser-diagnostics",
    "--data-dir", dataDir, "--static-dir", path.join(repository, "ui/dist"),
  ], {
    cwd: repository,
    env: { ...process.env, PYTHONUNBUFFERED: "1", PYTHONPATH: [path.join(repository, "src"), process.env.PYTHONPATH].filter(Boolean).join(path.delimiter) },
  });
  let output = "";
  const startupTimeout = Math.max(30_000, Number(process.env.NEBULA_TEST_CORE_STARTUP_TIMEOUT_MS) || 0);
  const origin = await new Promise<string>((resolve, reject) => {
    const timeout = setTimeout(() => reject(new Error(`Real Core did not become ready.\n${output}`)), startupTimeout);
    child.stdout.on("data", (chunk: Buffer) => {
      output += chunk.toString("utf8");
      const port = output.match(/"url"\s*:\s*"http:\/\/[^:"]+:(\d+)"/);
      if (port) { clearTimeout(timeout); resolve(`http://${localNetworkIpv4()}:${port[1]}`); }
    });
    child.stderr.on("data", (chunk: Buffer) => { output += chunk.toString("utf8"); });
    child.once("exit", (code) => { clearTimeout(timeout); reject(new Error(`Real Core exited with ${code}.\n${output}`)); });
  }).catch(error => withOwnedCleanup(async () => { throw error; }, [
    { name: "failed goal models fixture Core", dispose: () => stopCore({ process: child, dataDir, origin: "", token }) },
  ]));
  return { process: child, dataDir, origin, token };
}

async function stopCore(core: TestCore): Promise<void> {
  if (core.process.exitCode === null) {
    core.process.kill("SIGTERM");
    await Promise.race([
      new Promise<void>((resolve) => core.process.once("exit", () => resolve())),
      new Promise<void>((resolve) => setTimeout(resolve, 5_000)),
    ]);
    if (core.process.exitCode === null) core.process.kill("SIGKILL");
  }
  await stopCoreWorkers(core.dataDir);
  await removeCoreSockets(core.dataDir);
  await removeCoreData(core.dataDir);
}

async function pairBrowser(page: Page, core: TestCore, name: string): Promise<void> {
  const pairingApi = await playwrightRequest.newContext({ baseURL: `http://127.0.0.1:${new URL(core.origin).port}/api/v1/`, extraHTTPHeaders: { Authorization: `Bearer ${core.token}` } });
  const pairingResponse = await coreMutation(pairingApi, "post", "auth/pairings", { name });
  expect(pairingResponse.ok(), await pairingResponse.text()).toBe(true);
  const pairing = await pairingResponse.json() as { secret: string; confirmation_code: string };
  await pairingApi.dispose();
  await page.goto(`${core.origin}/#pair=${encodeURIComponent(pairing.secret)}&code=${encodeURIComponent(pairing.confirmation_code)}`);
  await page.getByLabel("Device name").fill(name);
  await page.getByRole("button", { name: "Pair device" }).click();
  await expect(page).toHaveURL(`${core.origin}/`, { timeout: 20_000 });
  await expect(page.locator(".app-shell")).toBeVisible({ timeout: 20_000 });
}

test("Butler goal models save by Work stage on production LAN Core", async ({ page }, testInfo) => {
  test.setTimeout(240_000);
  let core: TestCore | undefined;
  await withOwnedCleanup(async () => {
    core = await startCore();
    const api = await playwrightRequest.newContext({ baseURL: `${core.origin}/api/v1/`, extraHTTPHeaders: { Authorization: `Bearer ${core.token}` } });
    try {
      await waitForCoreApi(api, 90_000);
      const project = await coreMutation(api, "post", "engagements", { name: "Stage fixture", status: "active", metadata: {},
        work_stages: [{ key: "discovery", label: "Discovery" }, { key: "build", label: "Build" }] });
      expect(project.ok(), await project.text()).toBe(true);
      const provider = async (name: string, model: string) => {
        const response = await coreMutation(api, "post", "providers", { name, provider_type: "vllm", endpoint: "http://127.0.0.1:9/v1", enabled: true,
          is_local: true, model_allowlist: [model], privacy: { local_only: true, residency: [], permits_sensitive_data: false },
          metadata: { default_model: model, options: { context_window: 32768 } } });
        expect(response.ok(), await response.text()).toBe(true);
        return (await response.json() as { id: string }).id;
      };
      const fast = await provider("Fast fixture", "deepseek/deepseek-v4-reasoner-0925-fast");
      const deep = await provider("Deep fixture", "model-deep");
      type Read = { revision: number; stages: Array<{ stage: string; main: { profile_id: string; model: string } | null; alternatives?: Array<{ model: string }>; subagents?: { model: string } | null; deep_subagents?: { model: string } | null }>; stage_catalog: Array<{ label: string }>; pending_apply: boolean; bulk_check_in_tool_calls: number };
      const before = await (await api.get("butler/goal-models")).json() as Read;
      expect(before.stage_catalog.map(stage => stage.label)).toEqual(["Discovery", "Build"]);

      // The page is the production bundle Core serves.
      const build = await (await page.request.get(`${core.origin}/web-build.json`)).json() as { assets: Record<string, string> };
      const entry = Object.keys(build.assets).find(asset => asset.startsWith("assets/index-") && asset.endsWith(".js"));
      expect(entry).toBeTruthy();
      expect(createHash("sha256").update(await (await page.request.get(`${core.origin}/${entry}`)).body()).digest("hex")).toBe(build.assets[entry!]);

      await pairBrowser(page, core, "Goal models LAN browser");
      await page.goto(`${core.origin}/settings#butler-goal-models-settings`);
      const section = page.locator("#butler-goal-models-settings");
      const buildPicker = section.getByRole("combobox", { name: "Build main agent", exact: true });
      await expect(buildPicker).toBeVisible({ timeout: 30_000 });
      await expect(section.getByRole("combobox", { name: "Discovery main agent", exact: true })).toBeVisible();
      await expect(section.getByRole("button", { name: "Save" })).toBeDisabled();
      await section.getByRole("combobox", { name: "Any stage main agent", exact: true }).selectOption(`provider|${fast}|deepseek/deepseek-v4-reasoner-0925-fast`);
      await buildPicker.selectOption(`provider|${deep}|model-deep`);
      // Nothing is wider than the viewport.
      const width = page.viewportSize()!.width;
      for (const control of [buildPicker, section.getByRole("button", { name: "Save" })]) {
        const box = await control.boundingBox();
        expect(box && box.x >= 0 && box.x + box.width <= width + 1, `control fits ${width}px`).toBe(true);
      }
      // A stage's pickers neither overlap nor push the section sideways.
      const anyMain = await section.getByRole("combobox", { name: "Any stage main agent", exact: true }).boundingBox();
      const anyEffort = await section.getByRole("combobox", { name: "Any stage main agent effort", exact: true }).boundingBox();
      const buildMain = await buildPicker.boundingBox();
      await section.getByRole("combobox", { name: "Build bulk subagents", exact: true }).selectOption(`provider|${fast}|deepseek/deepseek-v4-reasoner-0925-fast`);
      await section.getByRole("combobox", { name: "Build deep subagents", exact: true }).selectOption(`provider|${deep}|model-deep`);
      const checkIn = section.getByRole("spinbutton", { name: /Bulk check-in/ });
      await checkIn.fill("90");
      const buildSubagents = await section.getByRole("combobox", { name: "Build bulk subagents", exact: true }).boundingBox();
      const buildDeep = await section.getByRole("combobox", { name: "Build deep subagents", exact: true }).boundingBox();
      const overlaps = (a: typeof anyMain, b: typeof anyMain) => Boolean(a && b && a.x < b.x + b.width - 1 && b.x < a.x + a.width - 1 && a.y < b.y + b.height - 1 && b.y < a.y + a.height - 1);
      expect(anyEffort, "provider effort picker shown").toBeTruthy();
      expect(overlaps(anyMain, anyEffort), "model and effort overlap").toBe(false);
      expect(overlaps(buildMain, buildSubagents), "model and subagents overlap").toBe(false);
      expect(overlaps(buildSubagents, buildDeep), "bulk and deep tiers overlap").toBe(false);
      for (const control of [checkIn, section.getByRole("combobox", { name: "Build deep subagents", exact: true })]) {
        const fit = await control.boundingBox();
        expect(fit && fit.x >= 0 && fit.x + fit.width <= width + 1, `tier control fits ${width}px`).toBe(true);
      }
      expect(await section.evaluate((element) => element.scrollWidth <= element.clientWidth + 1), "goal models scroll sideways").toBe(true);
      await section.getByRole("button", { name: "Save" }).click();
      await expect(section.getByText(/applies at Butler's next check-in/)).toBeVisible({ timeout: 30_000 });
      await page.screenshot({ path: testInfo.outputPath("goal-models.png"), fullPage: false });
      await testInfo.attach("goal-models", { path: testInfo.outputPath("goal-models.png"), contentType: "image/png" });

      // Core holds what the browser saved, waiting for the next check-in.
      const saved = await (await api.get("butler/goal-models")).json() as Read;
      expect(saved.revision).toBeGreaterThan(before.revision);
      expect(saved.pending_apply).toBe(true);
      expect(saved.stages.map(row => [row.stage, row.main?.profile_id, row.main?.model])).toEqual([["Build", deep, "model-deep"]]);
      expect(saved.stages.map(row => [row.subagents?.model, row.deep_subagents?.model])).toEqual([["deepseek/deepseek-v4-reasoner-0925-fast", "model-deep"]]);
      expect(saved.bulk_check_in_tool_calls).toBe(90);

      // A stage may list a second model, so Butler can move its goals between them.
      await section.getByRole("button", { name: "Add a model to Build" }).click();
      await section.getByRole("combobox", { name: "Build model 2", exact: true }).selectOption(`provider|${fast}|deepseek/deepseek-v4-reasoner-0925-fast`);
      const second = section.getByRole("combobox", { name: "Build model 2", exact: true });
      const box = await second.boundingBox();
      expect(box && box.x >= 0 && box.x + box.width <= width + 1, `second model fits ${width}px`).toBe(true);
      await section.getByRole("button", { name: "Save" }).click();
      await expect.poll(async () => ((await (await api.get("butler/goal-models")).json()) as Read).stages
        .map(row => [row.stage, row.main?.model, ...(row.alternatives ?? []).map(item => item.model)]), { timeout: 30_000 })
        .toEqual([["Build", "model-deep", "deepseek/deepseek-v4-reasoner-0925-fast"]]);
      // One listed model can have its own subagents; the stage's other models keep the stage's.
      await section.getByRole("button", { name: "Own subagents for Build model 2" }).click();
      const own2 = section.getByRole("combobox", { name: "Build model 2 subagents", exact: true });
      await own2.selectOption(`provider|${deep}|model-deep`);
      const ownBox = await own2.boundingBox();
      expect(ownBox && ownBox.x >= 0 && ownBox.x + ownBox.width <= width + 1, `own subagents fit ${width}px`).toBe(true);
      expect(overlaps(ownBox, await second.boundingBox()), "own subagents overlap their model").toBe(false);
      expect(await section.evaluate((element) => element.scrollWidth <= element.clientWidth + 1), "own subagents scroll sideways").toBe(true);
      await section.getByRole("button", { name: "Save" }).click();
      const ownModels = async () => ((await (await api.get("butler/goal-models")).json()) as { stages: Array<{ main: { subagents?: { model: string } }; alternatives: Array<{ subagents?: { model: string } }> }> }).stages
        .map(row => [row.main.subagents?.model ?? null, ...row.alternatives.map(item => item.subagents?.model ?? null)]);
      await expect.poll(ownModels, { timeout: 30_000 }).toEqual([[null, "model-deep"]]);
      await own2.scrollIntoViewIfNeeded();
      await page.screenshot({ path: testInfo.outputPath("goal-models-two.png"), fullPage: false });
      await testInfo.attach("goal-models-two", { path: testInfo.outputPath("goal-models-two.png"), contentType: "image/png" });

      // Work reaching a stage may open a goal of its own once a reviewer confirms the operator's condition.
      const own = section.getByRole("checkbox", { name: "Open a goal of its own for work at Build" });
      await own.check();
      await expect(section.getByRole("button", { name: "Save" })).toBeDisabled();
      const condition = section.getByRole("textbox", { name: "Build: a reviewer must confirm" });
      const done = section.getByRole("textbox", { name: "Build: done when, one per line" });
      await condition.fill("The design is shown to work, with a test anyone can repeat.");
      await done.fill("The build passes\nThe result is documented");
      for (const control of [condition, done]) {
        const fit = await control.boundingBox();
        expect(fit && fit.x >= 0 && fit.x + fit.width <= width + 1, `own goal field fits ${width}px`).toBe(true);
      }
      expect(overlaps(await condition.boundingBox(), await done.boundingBox()), "own goal fields overlap").toBe(false);
      expect(await section.evaluate((element) => element.scrollWidth <= element.clientWidth + 1), "own goal scrolls sideways").toBe(true);
      await own.scrollIntoViewIfNeeded();
      await page.screenshot({ path: testInfo.outputPath("goal-models-own-goal.png"), fullPage: false });
      await section.getByRole("button", { name: "Save" }).click();
      const handoff = { entry_check: "The design is shown to work, with a test anyone can repeat.", completion_criteria: ["The build passes", "The result is documented"] };
      await expect.poll(async () => ((await (await api.get("butler/goal-models")).json()) as { stages: Array<{ handoff?: unknown }> }).stages[0].handoff, { timeout: 30_000 }).toEqual(handoff);

      await page.reload();
      await expect(page.locator("#butler-goal-models-settings").getByRole("textbox", { name: "Build: a reviewer must confirm" })).toHaveValue(handoff.entry_check, { timeout: 30_000 });
      await expect(page.locator("#butler-goal-models-settings").getByRole("textbox", { name: "Build: done when, one per line" })).toHaveValue(handoff.completion_criteria.join("\n"));
      await expect(page.locator("#butler-goal-models-settings").getByRole("combobox", { name: "Build main agent", exact: true })).toHaveValue(`provider|${deep}|model-deep`, { timeout: 30_000 });
      await expect(page.locator("#butler-goal-models-settings").getByRole("combobox", { name: "Build model 2", exact: true })).toHaveValue(`provider|${fast}|deepseek/deepseek-v4-reasoner-0925-fast`);
      await expect(page.locator("#butler-goal-models-settings").getByRole("combobox", { name: "Build model 2 subagents", exact: true })).toHaveValue(`provider|${deep}|model-deep`);
      await expect(page.locator("#butler-goal-models-settings").getByRole("combobox", { name: "Any stage main agent", exact: true })).toHaveValue(`provider|${fast}|deepseek/deepseek-v4-reasoner-0925-fast`);
      await expect(page.locator("#butler-goal-models-settings").getByRole("combobox", { name: "Build deep subagents", exact: true })).toHaveValue(`provider|${deep}|model-deep`);
      await expect(page.locator("#butler-goal-models-settings").getByRole("spinbutton", { name: /Bulk check-in/ })).toHaveValue("90");
    } finally {
      await api.dispose();
    }
  }, [{ name: "Butler goal models fixture Core", dispose: async () => { if (core) await stopCore(core); } }]);
});

test("Butler independent reviewers save by Work stage on production LAN Core", async ({ page }, testInfo) => {
  test.setTimeout(240_000);
  let core: TestCore | undefined;
  await withOwnedCleanup(async () => {
    core = await startCore();
    const api = await playwrightRequest.newContext({ baseURL: `${core.origin}/api/v1/`, extraHTTPHeaders: { Authorization: `Bearer ${core.token}` } });
    try {
      await waitForCoreApi(api, 90_000);
      const project = await coreMutation(api, "post", "engagements", { name: "Reviewer fixture", status: "active", metadata: {},
        work_stages: [{ key: "discovery", label: "Discovery" }, { key: "build", label: "Build" }] });
      expect(project.ok(), await project.text()).toBe(true);
      const provider = async (name: string, model: string) => {
        const response = await coreMutation(api, "post", "providers", { name, provider_type: "vllm", endpoint: "http://127.0.0.1:9/v1", enabled: true,
          is_local: true, model_allowlist: [model], privacy: { local_only: true, residency: [], permits_sensitive_data: false },
          metadata: { default_model: model, options: { context_window: 32768 } } });
        expect(response.ok(), await response.text()).toBe(true);
        return (await response.json() as { id: string }).id;
      };
      const first = await provider("First reviewer fixture", "review-a");
      const second = await provider("Second reviewer fixture", "review-b");
      type Read = { revision: number; source: string; default: { reviewers: Array<{ model: string }> } | null; stages: Array<{ stage: string; reviewers: Array<{ profile_id: string; model: string }> }> };
      const before = await (await api.get("butler/reviewer-models")).json() as Read;

      await pairBrowser(page, core, "Reviewer LAN browser");
      await page.goto(`${core.origin}/settings#butler-reviewer-models-settings`);
      const section = page.locator("#butler-reviewer-models-settings");
      await expect(section.getByRole("button", { name: "Add a reviewer to Build" })).toBeVisible({ timeout: 30_000 });
      await expect(section.getByRole("button", { name: "Save reviewers" })).toBeDisabled();
      const defaultRow = section.locator('[data-stage="Any stage"]');
      const addReviewer = defaultRow.getByRole("button", { name: "Add a reviewer to Any stage" });
      const empty = await defaultRow.getByText("Not set", { exact: true }).boundingBox();
      const action = await addReviewer.boundingBox();
      expect(empty && action && action.y >= empty.y + empty.height + 5).toBe(true);
      await addReviewer.click();
      await section.getByRole("combobox", { name: "Any stage reviewer 1", exact: true }).selectOption(`provider|${first}|review-a`);
      await section.getByRole("button", { name: "Add a reviewer to Build" }).click();
      await section.getByRole("combobox", { name: "Build reviewer 1", exact: true }).selectOption(`provider|${second}|review-b`);
      await section.getByRole("button", { name: "Add a reviewer to Build" }).click();
      const buildSecond = section.getByRole("combobox", { name: "Build reviewer 2", exact: true });
      await buildSecond.selectOption(`provider|${first}|review-a`);
      const width = page.viewportSize()!.width;
      for (const control of [buildSecond, section.getByRole("button", { name: "Save reviewers" })]) {
        const box = await control.boundingBox();
        expect(box && box.x >= 0 && box.x + box.width <= width + 1, `control fits ${width}px`).toBe(true);
      }
      await section.getByRole("button", { name: "Save reviewers" }).click();
      await expect(section.getByText("Saved. The next review uses it.")).toBeVisible({ timeout: 30_000 });
      await expect(section.getByText(/in use/)).toBeVisible();
      await page.screenshot({ path: testInfo.outputPath("reviewer-models.png"), fullPage: false });
      await testInfo.attach("reviewer-models", { path: testInfo.outputPath("reviewer-models.png"), contentType: "image/png" });

      // Core holds what the browser saved, in order, and uses it from the next review.
      const saved = await (await api.get("butler/reviewer-models")).json() as Read;
      expect(saved.revision).toBeGreaterThan(before.revision);
      expect(saved.source).toBe("settings");
      expect(saved.default?.reviewers.map(item => item.model)).toEqual(["review-a"]);
      expect(saved.stages.map(row => [row.stage, ...row.reviewers.map(item => item.model)])).toEqual([["Build", "review-b", "review-a"]]);

      await page.reload();
      const reloaded = page.locator("#butler-reviewer-models-settings");
      await expect(reloaded.getByRole("combobox", { name: "Build reviewer 2", exact: true })).toHaveValue(`provider|${first}|review-a`, { timeout: 30_000 });
      await expect(reloaded.getByRole("combobox", { name: "Build reviewer 1", exact: true })).toHaveValue(`provider|${second}|review-b`);
      await expect(reloaded.getByRole("combobox", { name: "Any stage reviewer 1", exact: true })).toHaveValue(`provider|${first}|review-a`);
    } finally {
      await api.dispose();
    }
  }, [{ name: "Butler reviewer fixture Core", dispose: async () => { if (core) await stopCore(core); } }]);
});
