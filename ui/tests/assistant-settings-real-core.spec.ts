import {createHash} from "node:crypto";
import {expect, request, test} from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";
import {startApprovalCore} from "./fixtures/approval-core";
import {keyedCoreRequests} from "./fixtures/core-harness";
import {startLocalModelStub, stopLocalModelStub} from "./fixtures/model-stub";
import {clickAssistantSettings, coreConnected, pairRealCoreBrowser} from "./fixtures/operator-ui";
import {withOwnedCleanup} from "./fixtures/owned-cleanup";
import {localNetworkIpv4, startRealCore, stopRealCore} from "./fixtures/real-core";

const playwrightRequest = keyedCoreRequests(request);

test("assistant upgrade saves Assistant settings together and keeps a failed draft on production LAN Core", async ({page}, testInfo) => {
  test.setTimeout(100_000);
  const models = ["settings-model", "settings-model-next"];
  const model = await startLocalModelStub({models});
  await withOwnedCleanup(async () => {
    const core = await startRealCore({bindHost: "0.0.0.0", browserHost: localNetworkIpv4()});
    await withOwnedCleanup(async () => {
      const api = await playwrightRequest.newContext({baseURL: `${core.origin}/api/v1/`, extraHTTPHeaders: {Authorization: `Bearer ${core.token}`}});
      await withOwnedCleanup(async () => {
        const projectResponse = await api.post("engagements", {data: {name: "Assistant settings fixture", status: "active", metadata: {}}});
        expect(projectResponse.ok(), await projectResponse.text()).toBe(true);
        const project = await projectResponse.json() as {id: string};
        const providerResponse = await api.post("providers", {data: {
          name: "Assistant settings model fixture", provider_type: "vllm", endpoint: `${model.origin}/v1`,
          enabled: true, is_local: true, model_allowlist: models,
          privacy: {local_only: true, residency: [], permits_sensitive_data: false},
          metadata: {default_model: models[0]},
        }});
        expect(providerResponse.ok(), await providerResponse.text()).toBe(true);
        const provider = await providerResponse.json() as {id: string};
        const turn = await api.post("chat/completions", {data: {
          backend: "provider", provider_id: provider.id, model: models[0], engagement_id: project.id,
          messages: [{role: "user", content: "Create a synthetic conversation for the settings check."}],
          include_knowledge: false, stream: false,
        }});
        expect(turn.ok(), await turn.text()).toBe(true);
        const {session_id: sessionId} = await turn.json() as {session_id: string};
        const settingsPath = `chat-sessions/${sessionId}/assistant-config`;
        const readSettings = async () => {
          const response = await api.get(settingsPath);
          expect(response.ok(), await response.text()).toBe(true);
          return (await response.json()).settings;
        };
        const expected = {model: models[1], reasoning_effort: "high", planning_enabled: true};
        const writes: Array<{settings: Record<string, unknown>}> = [];
        let finishFirstSave!: () => void;
        const firstSaveHeld = new Promise<void>(resolve => { finishFirstSave = resolve; });
        await page.route(`**/api/v1/${settingsPath}`, async route => {
          if (route.request().method() !== "PATCH") return route.continue();
          writes.push(route.request().postDataJSON());
          if (writes.length !== 1) return route.continue();
          await firstSaveHeld;
          await route.fulfill({status: 503, json: {detail: "Synthetic settings save failure"}});
        });
        await pairRealCoreBrowser(page, core, "Assistant settings fixture");
        const conversationUrl = `${core.origin}/projects/${project.id}/workbench?view=chat&session=${sessionId}`;
        await page.goto(conversationUrl);
        await clickAssistantSettings(page);
        const dialog = page.getByRole("dialog", {name: "Assistant settings", exact: true});
        const modelPicker = dialog.getByRole("combobox", {name: "Chat model", exact: true});
        const effort = dialog.getByRole("combobox", {name: "Reasoning effort", exact: true});
        const plan = dialog.getByRole("checkbox", {name: /Ask for a plan first/});
        const save = dialog.getByRole("button", {name: "Save changes", exact: true});
        await expect(modelPicker).toHaveValue(models[0]);
        await expect(save).toBeDisabled();
        await modelPicker.selectOption(models[1]);
        await effort.selectOption("high");
        await plan.check();
        expect(await readSettings()).toMatchObject({model: models[0], planning_enabled: false});
        expect(writes).toHaveLength(0);

        await save.focus();
        await page.keyboard.press("Enter");
        try {
          await expect.poll(() => writes.length).toBe(1);
          const saving = dialog.getByRole("button", {name: "Saving…", exact: true});
          await expect(saving).toBeDisabled();
          await expect(saving.locator("svg")).toBeVisible();
          await expect(modelPicker).toBeDisabled();
        } finally { finishFirstSave(); }
        await expect(dialog.getByRole("alert")).toContainText("Synthetic settings save failure");
        await expect(modelPicker).toHaveValue(models[1]);
        await expect(effort).toHaveValue("high");
        await expect(plan).toBeChecked();
        await expect(save).toBeEnabled();
        await save.click();
        await expect(dialog.getByRole("status").filter({hasText: "Assistant settings saved"})).toBeVisible();
        expect(writes).toHaveLength(2);
        expect(writes[1].settings).toMatchObject(expected);
        expect(await readSettings()).toMatchObject(expected);
        await expect(save).toBeDisabled();
        await expect.poll(async () => (await save.boundingBox())?.height).toBeGreaterThanOrEqual(44);
        const bounds = await dialog.boundingBox();
        expect(bounds!.x).toBeGreaterThanOrEqual(0);
        expect(bounds!.x + bounds!.width).toBeLessThanOrEqual(page.viewportSize()!.width + 1);
        const a11y = await new AxeBuilder({page}).include(".chat-settings-actions").analyze();
        expect(a11y.violations).toEqual([]);

        await page.reload();
        await clickAssistantSettings(page);
        await expect(modelPicker).toHaveValue(models[1]);
        await expect(effort).toHaveValue("high");
        await expect(plan).toBeChecked();
        await effort.selectOption("low");
        await dialog.getByRole("button", {name: "Discard changes"}).click();
        await expect(effort).toHaveValue("high");
        expect(writes).toHaveLength(2);
        const bundle = await (await page.request.get(`${core.origin}/web-build.json`)).json() as {
          commit: string; builtAt: string; assets: Record<string, string>;
        };
        const entry = Object.keys(bundle.assets).find(asset => asset.startsWith("assets/SessionsPage-") && asset.endsWith(".js"));
        expect(entry).toBeTruthy();
        const asset = await (await page.request.get(`${core.origin}/${entry}`)).body();
        expect(createHash("sha256").update(asset).digest("hex")).toBe(bundle.assets[entry!]);
        const evidence = JSON.stringify({
          origin: core.origin, commit: bundle.commit, builtAt: bundle.builtAt, asset: entry,
          sha256: bundle.assets[entry!], viewport: page.viewportSize(),
        });
        console.info("ASSISTANT_SETTINGS_LAN", evidence);
        await testInfo.attach("assistant-settings-production", {body: evidence, contentType: "application/json"});
      }, [{name: "Core API", dispose: () => api.dispose()}]);
    }, [{name: "Core", dispose: () => stopRealCore(core)}]);
  }, [{name: "Model", dispose: () => stopLocalModelStub(model)}]);
});

test("assistant upgrade applies saved harness model and effort together on the next turn", async ({page}) => {
  test.setTimeout(90_000);
  const core = await startApprovalCore(localNetworkIpv4(), "settings");
  await withOwnedCleanup(async () => {
    const health = await core.api.post("harnesses/inert-fixture/health");
    expect(health.ok(), await health.text()).toBe(true);
    const pairing = await core.api.post(`http://127.0.0.1:${core.port}/api/v1/auth/pairings`, {data: {name: "Harness settings acceptance"}});
    expect(pairing.ok(), await pairing.text()).toBe(true);
    const {secret, confirmation_code: code} = await pairing.json();
    await page.goto(`${core.origin}/?view=chat#pair=${encodeURIComponent(secret)}&code=${encodeURIComponent(code)}`);
    await page.getByLabel("Device name").fill("Harness settings acceptance");
    await page.getByRole("button", {name: "Pair device", exact: true}).click();
    await expect(coreConnected(page)).toBeVisible({timeout: 20_000});
    await page.goto(`${core.origin}/?view=chat`);
    await page.getByRole("button", {name: "New chat", exact: true}).click();
    const composer = page.getByRole("textbox", {name: "Message the analyst assistant", exact: true});
    const send = page.getByRole("button", {name: "Send message", exact: true});
    const answer = page.locator(".chat-message.assistant .assistant-markdown").last();
    await composer.fill("Create the synthetic harness conversation.");
    await send.click();
    await expect(answer).toContainText("SETTINGS fixture low", {timeout: 20_000});
    await expect(answer).not.toHaveClass(/streaming/);
    const id = new URL(page.url()).searchParams.get("session");
    const read = async () => {
      const response = await core.api.get(`chat-sessions/${id}/assistant-config`);
      expect(response.ok(), await response.text()).toBe(true);
      return (await response.json()).settings;
    };
    await clickAssistantSettings(page);
    const settings = page.getByRole("dialog", {name: "Assistant settings", exact: true});
    await settings.getByRole("combobox", {name: "Chat harness model", exact: true}).selectOption("fixture-next");
    await settings.getByRole("combobox", {name: "Harness reasoning effort", exact: true}).selectOption("high");
    expect(await read()).toMatchObject({model: "fixture", harness_reasoning_effort: "low"});
    await settings.getByRole("button", {name: "Save changes", exact: true}).click();
    await expect(settings.getByRole("status").filter({hasText: "Assistant settings saved"})).toBeVisible();
    expect(await read()).toMatchObject({model: "fixture-next", harness_reasoning_effort: "high"});
    await settings.getByRole("button", {name: "Close assistant settings", exact: true}).click();
    await composer.fill("Use the saved harness settings for this synthetic message.");
    await send.click();
    await expect(answer).toContainText("SETTINGS fixture-next high", {timeout: 20_000});
    expect(new URL(page.url()).searchParams.get("session")).toBe(id);
  }, [{name: "Harness Core fixture", dispose: () => core.stop()}]);
});
