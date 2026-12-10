import AxeBuilder from "@axe-core/playwright";
import { createHash } from "node:crypto";
import { expect, request, test } from "@playwright/test";
import { coreMutation } from "./fixtures/core-api";
import { startLocalModelStub, stopLocalModelStub } from "./fixtures/model-stub";
import { pairRealCoreBrowser } from "./fixtures/operator-ui";
import { withOwnedCleanup } from "./fixtures/owned-cleanup";
import { localNetworkIpv4, startRealCore, stopRealCore } from "./fixtures/real-core";

test("assistant upgrade archives a released supervisor note on production LAN Core", async ({page}, testInfo) => {
  test.setTimeout(180_000);
  page.setDefaultTimeout(20_000);
  const core = await startRealCore({bindHost: "0.0.0.0", browserHost: localNetworkIpv4()});
  const model = await startLocalModelStub({responseContent: "Synthetic result.", streamDelayMs: 0});
  const api = await request.newContext({
    baseURL: `${core.origin}/api/v1/`, extraHTTPHeaders: {Authorization: `Bearer ${core.token}`},
  });
  await withOwnedCleanup(async () => {
    const build = await (await page.request.get(`${core.origin}/web-build.json`)).json() as {assets: Record<string, string>};
    const entry = Object.keys(build.assets).find(asset => /^assets\/index-.*\.js$/.test(asset))!;
    expect(entry).toBeTruthy();
    expect(createHash("sha256").update(await (await page.request.get(`${core.origin}/${entry}`)).body()).digest("hex"))
      .toBe(build.assets[entry]);
    const [{id: projectId}] = await (await api.get("engagements")).json() as Array<{id: string}>;
    const providerResponse = await coreMutation(api, "post", "providers", {
      name: "Goal archive fixture", provider_type: "vllm", endpoint: `${model.origin}/v1`,
      enabled: true, is_local: true, model_allowlist: ["security-model"],
      privacy: {local_only: true, residency: [], permits_sensitive_data: false},
      metadata: {default_model: "security-model"},
    });
    expect(providerResponse.ok(), await providerResponse.text()).toBe(true);
    const provider = await providerResponse.json() as {id: string; revision: number};
    const verified = await coreMutation(api, "post", `providers/${provider.id}/capabilities/verify`, {
      model: "security-model", expected_revision: provider.revision,
    });
    expect(verified.ok(), await verified.text()).toBe(true);
    const created = await coreMutation(api, "post", "chat/goal-conversations", {
      engagement_id: projectId, backend: "provider", provider_id: provider.id, model: "security-model",
      objective: "Read a synthetic result", completion_criteria: ["Read the result"], step_budget: 1,
    });
    expect(created.ok(), await created.text()).toBe(true);
    const {session} = await created.json() as {session: {id: string}};
    const goalPath = `chat/sessions/${session.id}/goal`;
    const original = "Use the first fixture value.";
    const replacement = "Use the second fixture value.";
    const first = await coreMutation(api, "post", `${goalPath}/notes`, {
      text: original, release_condition: {kind: "until_note_superseded"},
    });
    expect(first.ok(), await first.text()).toBe(true);
    const {note_id: retiredId} = await first.json() as {note_id: string};

    await page.addInitScript(id => localStorage.setItem("nebula.engagement", id), projectId);
    await pairRealCoreBrowser(page, core, "Goal archive LAN browser", {requireReady: false});
    await page.goto(`${core.origin}/?view=chat&session=${session.id}`);

    const panel = page.getByRole("region", {name: "Conversation goal"});
    const reveal = page.getByRole("button", {name: /^(Open goal|View full goal and evidence gates)$/});
    const showGoal = async () => {
      const heading = panel.locator(".chat-goal-heading");
      await expect.poll(async () => await reveal.isVisible() || await heading.isVisible()).toBe(true);
      if (await reveal.isVisible()) {
        await reveal.focus();
        await reveal.press("Enter");
      }
      await expect(heading).toContainText("Read a synthetic result");
      const expand = panel.getByRole("button", {name: "Expand goal controls"});
      if (await expand.isVisible()) await expand.click();
    };
    await showGoal();
    await panel.getByText("Supervisor notes · 1", {exact: true}).click();
    await expect(panel.getByText(original)).toBeVisible();
    await expect(panel.getByText("Archived supervisor notes", {exact: false})).toHaveCount(0);

    await panel.getByRole("button", {name: "Add note", exact: true}).click();
    await panel.getByRole("textbox", {name: "Supervisor note"}).fill(replacement);
    await panel.getByRole("button", {name: "Add note", exact: true}).last().click();
    await expect(panel.getByText("Supervisor notes · 2", {exact: true})).toBeVisible();
    await panel.getByRole("button", {name: "Start", exact: true}).click();

    await expect.poll(async () => {
      const result = await api.get(goalPath);
      const saved = await result.json() as {supervisor_notes: Array<{text: string}>; metadata: {pruned_supervisor_notes?: Array<{id: string}>}};
      return {
        active: saved.supervisor_notes.map(note => note.text),
        archiveIds: saved.metadata.pruned_supervisor_notes?.map(note => note.id),
      };
    }, {timeout: 45_000}).toEqual({active: [replacement], archiveIds: [retiredId]});

    await expect(panel.getByText("Archived supervisor notes · 1", {exact: true})).toBeVisible({timeout: 20_000});
    await page.reload();
    await showGoal();
    const archive = panel.locator("details").filter({has: page.getByText("Archived supervisor notes · 1", {exact: true})});
    await expect(archive.getByText(original)).toBeHidden();
    await archive.locator("summary").focus();
    await archive.locator("summary").press("Enter");
    await expect(archive.getByText(original)).toBeVisible();
    await expect(archive.getByRole("button", {name: "Remove note"})).toHaveCount(0);
    expect((await new AxeBuilder({page}).include(".chat-goal-notes").analyze()).violations).toEqual([]);
    console.log(`Supervisor note archive: ${core.origin}, production build ${entry}, ${testInfo.project.name}`);
  }, [
    {name: "Core API client", dispose: () => api.dispose()},
    {name: "local model", dispose: () => stopLocalModelStub(model)},
    {name: "Core fixture", dispose: () => stopRealCore(core)},
  ]);
});
