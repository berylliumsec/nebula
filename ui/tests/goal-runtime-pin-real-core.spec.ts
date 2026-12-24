import { expect, request, test } from "@playwright/test";
import { coreMutation } from "./fixtures/core-api";
import { startLocalModelStub, stopLocalModelStub } from "./fixtures/model-stub";
import { clickAssistantSettings, pairRealCoreBrowser } from "./fixtures/operator-ui";
import { withOwnedCleanup } from "./fixtures/owned-cleanup";
import { localNetworkIpv4, startRealCore, stopRealCore } from "./fixtures/real-core";

test("assistant upgrade pins a goal to its model from Assistant settings and it survives reload on production LAN Core", async ({page}) => {
  test.setTimeout(180_000);
  page.setDefaultTimeout(20_000);
  const core = await startRealCore({bindHost: "0.0.0.0", browserHost: localNetworkIpv4()});
  const model = await startLocalModelStub({responseContent: "Synthetic result.", streamDelayMs: 0});
  const api = await request.newContext({
    baseURL: `${core.origin}/api/v1/`, extraHTTPHeaders: {Authorization: `Bearer ${core.token}`},
  });
  await withOwnedCleanup(async () => {
    const [{id: projectId}] = await (await api.get("engagements")).json() as Array<{id: string}>;
    const providerResponse = await coreMutation(api, "post", "providers", {
      name: "Goal pin fixture", provider_type: "vllm", endpoint: `${model.origin}/v1`,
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
      objective: "Keep this synthetic goal on its model", completion_criteria: ["Done"], step_budget: 1,
    });
    expect(created.ok(), await created.text()).toBe(true);
    const {session} = await created.json() as {session: {id: string}};
    const pinnedBy = async () => {
      const read = await api.get(`chat-sessions/${session.id}`);
      expect(read.ok(), await read.text()).toBe(true);
      const routing = (await read.json() as {metadata: Record<string, any>}).metadata.goal_runtime_routing;
      return routing?.released ? routing.released_by : null;
    };

    await page.addInitScript(id => localStorage.setItem("nebula.engagement", id), projectId);
    await pairRealCoreBrowser(page, core, "Goal pin LAN browser", {requireReady: false});
    await page.goto(`${core.origin}/?view=chat&session=${session.id}`);
    await clickAssistantSettings(page);
    const settings = page.getByRole("dialog", {name: "Assistant settings", exact: true});
    const keep = settings.getByRole("switch", {name: "Keep this goal on this model"});
    await expect(keep).not.toBeChecked();
    await keep.click();
    await expect(keep).toBeChecked();
    await expect.poll(pinnedBy).toBe("operator");
    await expect(settings.getByText(/Pinned by you/)).toBeVisible();
    // The checkbox sits beside its text and long descriptions wrap inside the card.
    for (const guide of ["keep-goal-on-model", "plan-before-acting"]) {
      const card = settings.locator(`[data-guide="${guide}"]`);
      await card.scrollIntoViewIfNeeded();
      const layout = await card.evaluate(element => {
        const edges = (target: Element) => target.getBoundingClientRect();
        const outer = edges(element), box = edges(element.querySelector("input")!), text = edges(element.querySelector("span")!);
        const parts = [...element.querySelectorAll("input, span, strong, small")].map(edges);
        return {
          contained: parts.every(part => part.left >= outer.left && part.right <= outer.right && part.top >= outer.top && part.bottom <= outer.bottom),
          beside: box.right <= text.left && box.top < text.bottom && box.bottom > text.top,
        };
      });
      expect(layout, guide).toEqual({contained: true, beside: true});
    }

    await page.reload();
    await clickAssistantSettings(page);
    await expect(page.getByRole("dialog", {name: "Assistant settings", exact: true}).getByRole("switch", {name: "Keep this goal on this model"})).toBeChecked();
    await page.getByRole("dialog", {name: "Assistant settings", exact: true}).getByRole("switch", {name: "Keep this goal on this model"}).click();
    await expect.poll(pinnedBy).toBe(null);
  }, [
    {name: "Goal pin API context", dispose: () => api.dispose()},
    {name: "Goal pin model stub", dispose: () => stopLocalModelStub(model)},
    {name: "Goal pin Core", dispose: () => stopRealCore(core)},
  ]);
});
