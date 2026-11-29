import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Locator, type Page } from "@playwright/test";

// Mocked Core: every route the chat Workbench reads at boot answers with a
// minimal truthful shape, and each journey adds its own conversation.
const entity = { created_at: "2026-11-28T10:00:00Z", updated_at: "2026-11-28T10:01:00Z", revision: 1 };
const project = "scratch-project";
const MIN_TOUCH_TARGET = 44;

// Service-worker-owned requests bypass Playwright routes after a reload.
test.use({ serviceWorkers: "block" });

function expectTouchTarget(measurement: number | undefined, label: string) {
  // Device-pixel scaling can measure a 44px control as 43.99997px.
  expect(Math.round((measurement ?? 0) * 100) / 100, label).toBeGreaterThanOrEqual(MIN_TOUCH_TARGET);
}

async function installCore(page: Page) {
  await page.addInitScript(() => {
    if (localStorage.getItem("nebula.theme") === null) localStorage.setItem("nebula.theme", "zero-dark");
  });
  await page.context().route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    let body: unknown = [];
    let status = 200;
    if (path.includes("/chat/sessions/") && path.endsWith("/queue")) body = { revision: 0, paused: false, items: [] };
    else if (path.includes("/chat/sessions/") && path.endsWith("/task-plans")) body = { plans: [], directives: [] };
    else if (path.includes("/chat/sessions/") && path.endsWith("/state")) body = {
      schema: "nebula.session-state/v1", session_id: path.split("/").at(-2), revision: 1, turn_id: null, harness_turn_id: null,
      execution: "idle", busy: false, detail: "", connection: "connected", actions: [], pending: [], decisions: [],
    };
    else if (path.includes("/chat/sessions/") && path.endsWith("/goal")) { status = 404; body = { detail: "Goal not found" }; }
    else if (path.includes("/chat/sessions/") && path.endsWith("/catch-up")) body = { initialized: true, revision: 0, through_at: entity.updated_at, items: [], pending: [], truncated: false };
    else if (path.includes("/chat/sessions/") && path.endsWith("/pending-turn")) body = null;
    else if (path.endsWith("/health")) body = { status: "ok", version: "3.0.0", mode: "local", runner: "ready", human_pty: "unavailable", container_terminal: "configured", diagnostics: { writable: true, degraded: false, browser_event_ingress: "enabled" } };
    else if (path.endsWith("/credentials/vault")) body = { state: "available" };
    else if (path.endsWith("/setup/status")) body = {
      core: { status: "ready", detail: null }, scratch_project_id: project,
      terminal: { status: "ready", runner_profile_id: "local", candidates: [], detail: "Ready." },
      assistant: { status: "ready", provider_profile_id: null, detail: null },
    };
    else if (path.endsWith("/engagements")) body = [{ ...entity, id: project, name: "Scratch Project", description: "", status: "active", tags: [], metadata: { created_by: "system:bootstrap", bootstrap_kind: "scratch_project_v1" } }];
    else if (path.endsWith("/storage")) body = { sources: [], devices: [], volumes: [], incidents: [], actions: [], dispatches: [] };
    else if (path.endsWith("/workspace")) body = { engagement_id: project, path: "", entries: [], offset: 0, next_offset: null, total: 0 };
    await route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
  });
}

function message(sessionId: string, id: string, sequence: number, role: "user" | "assistant", content: string, extra: Record<string, unknown> = {}) {
  return { ...entity, id, engagement_id: project, session_id: sessionId, sequence, role, content, citations: [], metadata: {}, ...extra };
}

async function activate(target: Locator) {
  if (test.info().project.use.hasTouch) await target.tap();
  else await target.click();
}

async function expectNoHorizontalOverflow(page: Page, block: Locator) {
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  const geometry = await block.evaluate(element => ({ left: element.getBoundingClientRect().left, right: element.getBoundingClientRect().right, scrollWidth: element.scrollWidth, clientWidth: element.clientWidth, viewport: innerWidth }));
  expect(geometry.left).toBeGreaterThanOrEqual(0);
  expect(geometry.right).toBeLessThanOrEqual(geometry.viewport + 1);
  expect(geometry.scrollWidth).toBeLessThanOrEqual(geometry.clientWidth + 1);
}

// A provider tool turn: step 1 thought, wrote an update and called one tool;
// step 2 thought again and answered. A second turn hid its first thought and
// stopped after thinking without an answer.
const providerSession = "work-steps-chat";
const firstThought = "Look for the saved **evidence** first.";
const secondThought = "The search found two records; answer from them.";
const progress = "I am searching the saved evidence.";
const answer = "Both records confirm the banner.";
const finalThought = "I have enough to answer, but I ran out of steps.";
const at = (seconds: number) => new Date(Date.UTC(2026, 10, 28, 10, 0, seconds)).toISOString();

const workProvider = {
  ...entity, id: "provider-work", name: "Work provider", provider_type: "vllm", endpoint: "http://127.0.0.1:8000/v1",
  enabled: true, is_local: true, secret_ref: null, model_allowlist: ["work-model"], capabilities: { streaming: true, tools: true },
  privacy: { local_only: true, permits_sensitive_data: true }, metadata: { default_model: "work-model" },
};

async function installProviderConversation(page: Page) {
  await installCore(page);
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat-sessions")) return route.fulfill({ json: [{
      ...entity, id: providerSession, engagement_id: project, title: "Saved work steps", backend: "provider",
      provider_profile_id: "provider-work", model: "work-model", metadata: {},
    }] });
    if (path.endsWith("/providers") && route.request().method() === "GET") return route.fulfill({ json: [workProvider] });
    if (path.endsWith(`/providers/${workProvider.id}/health`)) return route.fulfill({ json: { provider_id: workProvider.id, healthy: true, models: ["work-model"] } });
    if (path.endsWith(`/chat/sessions/${providerSession}/messages`)) return route.fulfill({ json: [
      message(providerSession, "steps-user", 1, "user", "Check the banner evidence."),
      message(providerSession, "steps-answer", 2, "assistant", `${progress}\n\n${answer}`, {
        reasoning: `${firstThought}\n\n${secondThought}`,
        usage: { input_tokens: 40, output_tokens: 300, total_tokens: 340, reasoning_tokens: 180 },
        elapsed_ms: 9_000,
        metadata: {
          progress_prefix_utf16_length: progress.length,
          tool_results: [{ tool_call_id: "call-search", capability: "Search evidence", status: "complete", summary: "Found two relevant evidence records.", evidence_ids: [], result_artifact_id: null }],
          work_steps: [
            { step: 1, started_at: at(0), ended_at: at(6), thought_chars: firstThought.length, progress_chars: progress.length, tool_call_ids: ["call-search"], visibility: "summary", reasoning_tokens: 120 },
            { step: 2, started_at: at(7), ended_at: at(9), thought_chars: secondThought.length, progress_chars: 0, tool_call_ids: [], visibility: "raw", reasoning_tokens: 60 },
          ],
        },
      }),
      message(providerSession, "hidden-user", 3, "user", "Summarize what you found."),
      message(providerSession, "hidden-answer", 4, "assistant", "", {
        reasoning: finalThought,
        elapsed_ms: 5_000,
        metadata: {
          work_steps: [
            { step: 1, started_at: at(20), ended_at: at(23), thought_chars: 0, progress_chars: 0, tool_call_ids: [], visibility: "hidden", reasoning_tokens: 512 },
            { step: 2, started_at: at(23), ended_at: at(25), thought_chars: finalThought.length, progress_chars: 0, tool_call_ids: [], visibility: "summary" },
          ],
        },
      }),
    ] });
    return route.fallback();
  });
}

test("work block shows saved provider steps in the order they happened", async ({ page }, info) => {
  await installProviderConversation(page);
  await page.goto(`/?view=chat&session=${providerSession}`);
  const reply = page.locator("#chat-message-steps-answer");
  await expect(reply.locator(".chat-message-body > .assistant-markdown")).toHaveText(answer, { timeout: 20_000 });
  const work = reply.getByRole("region", { name: /^Work summary for message/ });
  const header = work.locator(".work-header");
  await expect(header).toHaveAttribute("aria-expanded", "false");
  await expect(header).toContainText("Worked for 9s");
  await expect(header).toContainText("2 thoughts · 1 action · 1 update");
  // The block stays above the answer after the turn finishes.
  expect(await work.evaluate(element => Boolean(element.compareDocumentPosition(element.closest(".chat-message")!.querySelector(".chat-message-body > .assistant-markdown")!) & Node.DOCUMENT_POSITION_FOLLOWING))).toBe(true);
  // A finished turn keeps its thinking and progress out of the collapsed receipt.
  await expect(work.getByText(progress)).toHaveCount(0);
  await expect(reply.locator(".chat-message-usage summary")).toContainText("180 thinking");
  expectTouchTarget((await header.boundingBox())?.height, "work header height");
  expect((await new AxeBuilder({ page }).include(".work-block").analyze()).violations).toEqual([]);

  await activate(header);
  await expect(header).toHaveAttribute("aria-expanded", "true");
  const timeline = work.getByRole("list", { name: "Work, oldest first" });
  const rows = timeline.locator(":scope > li");
  await expect(rows).toHaveCount(4);
  expect(await rows.evaluateAll(items => items.map(item => item.classList.contains("work-thought") ? "thought" : item.classList.contains("work-update") ? "update" : "action")))
    .toEqual(["thought", "update", "action", "thought"]);
  await expect(rows.nth(0).locator(".work-row-title")).toContainText("Thought · 6s");
  await expect(rows.nth(0).locator(".work-tag")).toHaveText("summary");
  await expect(rows.nth(0)).toContainText("120 thinking tokens");
  await expect(rows.nth(0).locator(".work-thought-text strong")).toHaveText("evidence");
  await expect(rows.nth(1)).toHaveText(progress);
  await expect(rows.nth(2).locator(".work-action-label")).toHaveText("Search evidence");
  await expect(rows.nth(3).locator(".work-row-title")).toContainText("Thought · 2s");
  await expect(rows.nth(3).locator(".work-tag")).toHaveText("raw");
  await expect(rows.nth(3)).toContainText(secondThought);

  const action = rows.nth(2).locator("details.work-action-details");
  await expect(action).not.toHaveAttribute("open");
  await activate(action.locator(":scope > summary"));
  await expect(action).toHaveAttribute("open", "");
  await expect(action).toContainText("Found two relevant evidence records.");
  if (info.project.use.hasTouch) expectTouchTarget((await action.locator(":scope > summary").boundingBox())?.height, "action summary height");
  expect((await new AxeBuilder({ page }).include(".work-block").analyze()).violations).toEqual([]);
  await expectNoHorizontalOverflow(page, work);

  await page.reload();
  await expect(reply.locator(".chat-message-body > .assistant-markdown")).toHaveText(answer, { timeout: 20_000 });
  await expect(header).toHaveAttribute("aria-expanded", "false");
  await activate(header);
  await expect(rows).toHaveCount(4);
  await page.screenshot({ path: info.outputPath("work-block-provider-steps.png"), fullPage: true });
});

test("work block names hidden thinking and offers the answer after a thinking-only turn", async ({ page }, info) => {
  await installProviderConversation(page);
  await page.goto(`/?view=chat&session=${providerSession}`);
  const reply = page.locator("#chat-message-hidden-answer");
  const noAnswer = reply.getByRole("status").filter({ hasText: "No answer came back" });
  await expect(noAnswer).toBeVisible({ timeout: 20_000 });
  await expect(noAnswer).toContainText("Its thinking is saved in the work above.");
  const work = reply.getByRole("region", { name: /^Work summary for message/ });
  // A turn that only thought reads as thinking, and the block sits above the notice.
  await expect(work.locator(".work-header")).toContainText("Thought for 5s");
  await expect(work.locator(".work-header")).toContainText("2 thoughts");
  expect(await work.evaluate((element, notice) => Boolean(element.compareDocumentPosition(notice!) & Node.DOCUMENT_POSITION_FOLLOWING), await noAnswer.elementHandle())).toBe(true);
  await activate(work.locator(".work-header"));
  const rows = work.getByRole("list", { name: "Work, oldest first" }).locator(":scope > li");
  await expect(rows).toHaveCount(2);
  await expect(rows.nth(0).locator(".work-row-title")).toContainText("Thought · 3s");
  await expect(rows.nth(0).locator(".work-tag")).toHaveText("hidden");
  await expect(rows.nth(0)).toContainText("512 thinking tokens");
  await expect(rows.nth(0)).toContainText("The model did not share its thinking text for this step.");
  await expect(rows.nth(1)).toContainText(finalThought);
  expect((await new AxeBuilder({ page }).include(".work-block").include(".work-no-answer").analyze()).violations).toEqual([]);

  const ask = noAnswer.getByRole("button", { name: "Ask for the answer" });
  if (info.project.use.hasTouch) expectTouchTarget((await ask.boundingBox())?.height, "Ask for the answer height");
  await activate(ask);
  const composer = page.getByRole("textbox", { name: "Message the analyst assistant" });
  await expect(composer).toHaveValue("Give me your answer now, from what you have found so far.");
  await expect(composer).toBeFocused();
  // An operator's own draft is never replaced.
  await composer.fill("My own follow-up");
  await activate(ask);
  await expect(composer).toHaveValue("My own follow-up");
  await page.screenshot({ path: info.outputPath("work-block-no-answer.png"), fullPage: true });
});

// A saved harness turn: an update, a thought, a tool that failed and one that
// succeeded. The failure stays visible while the block is collapsed.
const harnessSession = "work-harness-chat";
const harnessTurn = "work-harness-turn";

async function installHarnessConversation(page: Page) {
  await installCore(page);
  const event = (sequence: number, itemId: string, kind: string, status: string, title: string, extra: Record<string, unknown> = {}) => ({
    id: `work-event-${sequence}`, type: "item_upsert", schema_version: "nebula.harness-activity/v2", sequence,
    vendor: "codex_app_server", harness_session_id: "work-harness-session", harness_turn_id: harnessTurn,
    item_id: itemId, item_kind: kind, item_status: status, title, artifact_ids: [], payload: {},
    occurred_at: at(sequence), ...extra,
  });
  const events = [
    { ...event(1, "commentary", "reasoning", "completed", "Commentary"), type: "output_delta", stream: "commentary", delta: "I will scan the lab host first." },
    event(2, "reasoning-1", "reasoning", "completed", "Reasoning", { payload: { reasoning_summary_state: "available", reasoning_summary_text: "The scanner needs the lab address." } }),
    event(3, "scan", "tool", "failed", "Run lab scanner", { summary: "scanner exited with status 2", payload: { error: "scanner exited with status 2" } }),
    event(4, "read", "tool", "completed", "Read saved notes", { summary: "Read the saved notes." }),
  ];
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/harnesses")) return route.fulfill({ json: [{
      ...entity, id: "work-harness", name: "Codex", kind: "codex_app_server", connection_mode: "spawn", transport: "stdio",
      executable: "codex", endpoint: null, auth_mode: "existing_session", secret_ref: null, default_model: "gpt-6-sol", enabled: true,
      privacy: { local_only: true, permits_sensitive_data: true },
      capabilities: { models: ["gpt-6-sol"], checked_at: entity.updated_at, authentication_state: "verified" },
    }] });
    if (path.endsWith("/chat-sessions")) return route.fulfill({ json: [{
      ...entity, id: harnessSession, engagement_id: project, title: "Saved harness work", backend: "harness",
      harness_profile_id: "work-harness", harness_session_id: "work-harness-session", model: "gpt-6-sol", metadata: {},
    }] });
    if (path.endsWith(`/chat/sessions/${harnessSession}/messages`)) return route.fulfill({ json: [
      message(harnessSession, "harness-user", 1, "user", "Scan the lab host."),
      message(harnessSession, "harness-answer", 2, "assistant", "The scan failed; the saved notes are below.", { metadata: { harness_turn_id: harnessTurn } }),
    ] });
    if (path.endsWith(`/harness-turns/${harnessTurn}/events`)) return route.fulfill({ json: { events, next_sequence: events.length } });
    if (path.endsWith(`/harness-turns/${harnessTurn}/interactions`)) return route.fulfill({ json: [] });
    if (path.endsWith("/harness-sessions/work-harness-session/activity")) return route.fulfill({ json: {
      session_id: "work-harness-session", session_status: "idle", busy: false, live: true, turn_id: harnessTurn,
      turn_status: "complete", turn_origin: "chat", started_at: at(0), last_activity_at: at(5), detail: "Harness is ready.",
    } });
    return route.fallback();
  });
}

test("work block keeps a failed harness action visible while collapsed", async ({ page }, info) => {
  await installHarnessConversation(page);
  await page.goto(`/?view=chat&session=${harnessSession}`);
  const reply = page.locator("#chat-message-harness-answer");
  await expect(reply).toContainText("The scan failed; the saved notes are below.", { timeout: 20_000 });
  const work = reply.getByRole("region", { name: /^Work summary for message/ });
  const header = work.locator(".work-header");
  const failures = work.getByRole("list", { name: "Failed actions" });
  await expect(failures).toBeVisible();
  await expect(failures.locator("li")).toHaveCount(1);
  await expect(failures).toContainText("Run lab scanner");
  await expect(header).toHaveAttribute("aria-expanded", "false");
  await expect(header).toContainText(/1 thought/);
  await expect(header).toContainText(/1 update/);
  expectTouchTarget((await header.boundingBox())?.height, "work header height");
  expect((await new AxeBuilder({ page }).include(".work-block").analyze()).violations).toEqual([]);

  await activate(header);
  await expect(failures).toHaveCount(0);
  const rows = work.getByRole("list", { name: "Work, oldest first" }).locator(":scope > li");
  expect(await rows.evaluateAll(items => items.map(item => item.classList.contains("work-thought") ? "thought" : item.classList.contains("work-update") ? "update" : "action")))
    .toEqual(["update", "thought", "action", "action"]);
  await expect(rows.nth(0)).toContainText("I will scan the lab host first.");
  await expect(rows.nth(1)).toContainText("The scanner needs the lab address.");
  await expect(rows.nth(2)).toHaveClass(/status-failed/);
  await expect(rows.nth(2).locator(".work-action-label")).toHaveText("Run lab scanner");
  expect((await new AxeBuilder({ page }).include(".work-block").analyze()).violations).toEqual([]);
  await expectNoHorizontalOverflow(page, work);
  await page.screenshot({ path: info.outputPath("work-block-harness-failure.png"), fullPage: true });
});

test("work block fits a 320 px phone without horizontal scrolling", async ({ page }, info) => {
  test.skip(!info.project.use.isMobile && info.project.name !== "narrow", "Phone geometry is checked in the phone projects.");
  await page.setViewportSize({ width: 320, height: 700 });
  await installProviderConversation(page);
  await page.goto(`/?view=chat&session=${providerSession}`);
  const reply = page.locator("#chat-message-steps-answer");
  await expect(reply.locator(".chat-message-body > .assistant-markdown")).toHaveText(answer, { timeout: 20_000 });
  const work = reply.getByRole("region", { name: /^Work summary for message/ });
  const header = work.locator(".work-header");
  // The "Show work" label hides on phones; the header text still names the control and aria-expanded its state.
  await expect(work.locator(".work-toggle")).toBeHidden();
  await expect(header).toHaveAccessibleName(/^Worked for 9s/);
  await expect(header).toHaveAttribute("aria-expanded", "false");
  expectTouchTarget((await header.boundingBox())?.height, "work header height");
  await expectNoHorizontalOverflow(page, work);
  await activate(header);
  await activate(work.locator("details.work-action-details > summary"));
  await expect(work).toContainText("Found two relevant evidence records.");
  await expectNoHorizontalOverflow(page, work);
  expect((await new AxeBuilder({ page }).include(".work-block").analyze()).violations).toEqual([]);
  await page.screenshot({ path: info.outputPath("work-block-320.png"), fullPage: true });
});
