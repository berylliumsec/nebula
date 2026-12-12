import AxeBuilder from "@axe-core/playwright";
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
 * Butler check-ins on a production-built LAN Core: finished Butler checks from
 * two projects (seeded as synthetic recovery cases) appear in Butler mode's
 * Check-ins section, newest first, with the Needs you badge; the result filter
 * narrows the list through Core; a row expands to Butler's reply and opens
 * the check chat; and the section survives a reload through its URL.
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
  const dataDir = await mkdtemp(path.join(tmpdir(), "nebula-butler-checkins-core-"));
  const token = "butler-checkins-test-administration-token";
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
    { name: "failed check-ins fixture Core", dispose: () => stopCore({ process: child, dataDir, origin: "", token }) },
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

/** Synthetic finished checks, written to the test Core's own database. */
function seedChecks(core: TestCore, alpha: string, beta: string): void {
  const python = process.env.NEBULA_TEST_PYTHON ?? path.join(path.dirname(commonGitDir), ".venv/bin/python");
  const seeded = spawnSync(python, ["-c", `
import asyncio, sys
from datetime import timedelta
from pathlib import Path
from nebula.v3.async_utils import close_store_resources
from nebula.v3.domain import ButlerRecoveryCase, ChatMessage, ChatSession, ChatTurn, utc_now
from nebula.v3.storage import NebulaStore

async def seed():
    store = NebulaStore(Path(sys.argv[1]) / "nebula.db")
    try:
        now = utc_now()
        alpha, beta = sys.argv[2], sys.argv[3]
        await store.create(ChatSession(id="checkins-goal-chat", engagement_id=beta, title="Sample parser fixture", model="test-model", provider_profile_id="provider-1"))
        await store.create(ChatSession(id="checkins-check-chat", engagement_id=beta, title="Butler check fixture", model="test-model", provider_profile_id="provider-1", metadata={"control_assistant": True}))
        late_message = await store.create(ChatMessage(
            engagement_id=beta, session_id="checkins-goal-chat", sequence=1,
            role="assistant", content="The fixture work finished.",
        ))
        late_turn = await store.create(ChatTurn(
            engagement_id=beta, session_id="checkins-goal-chat", model="test-model",
            provider_profile_id="provider-1", status="complete", final_message_id=late_message.id,
        ))
        await store.create(ChatSession(
            id="checkins-live-chat", engagement_id=alpha, title="Live scheduled fixture",
            model="test-model", provider_profile_id="provider-1", metadata={"control_assistant": True},
        ))
        await store.create(ButlerRecoveryCase(
            id="checkins-running", engagement_id=alpha, trigger="periodic",
            signal="butler.global_periodic_check", source_event_id="checkins-running-event",
            source_event_sequence=99, authority_revision=1, status="investigating",
            summary="Live scheduled fixture", started_at=now - timedelta(minutes=4),
            investigation_session_id="checkins-live-chat",
        ))
        roster = [
            {"project_id": alpha, "name": "Alpha idle at check time", "status": "active"},
            {"project_id": beta, "name": "Beta fixture", "status": "active"},
        ]
        rows = [
            ("needs", beta, "needs_attention", 5, 'goal "Sample parser fixture" blocked', "Waiting for an operator decision to run the next step.\\n\\nApprove or deny it in the chat.", "checkins-goal-chat", "checkins-check-chat"),
            ("wide", alpha, "resolved", 25, "scheduled goal coverage", "Assessed the eligible goal.", None, None),
            ("fixed", alpha, "resolved", 40, "host command stalled", "Restarted the stalled build; Core confirmed progress.", None, None),
            ("unsure", beta, "uncertain", 90, "subagent failed twice", "Retried with a smaller batch; Core could not confirm the repair.", None, None),
        ]
        for number, (key, project, status, minutes, summary, reply, source, check) in enumerate(rows, start=1):
            scheduled = key == "wide"
            await store.create(ButlerRecoveryCase(
                id=f"checkins-{key}", engagement_id=project, trigger="periodic" if scheduled else "immediate", signal="butler.global_periodic_check" if scheduled else "goal.blocked",
                source_event_id=f"checkins-event-{number}", source_event_sequence=number, authority_revision=1,
                summary=summary, status=status, check_summary=reply, source_session_id=source,
                investigation_session_id=check, finished_at=now - timedelta(minutes=minutes),
                summary_post={"state": "queued", "reason": "summary_or_decision"},
                goal_checklist_started_at=now if scheduled else None,
                dialogue_pending_turns=[
                    {"project_id": beta, "session_id": source, "turn_id": late_turn.id}
                ] if key == "needs" else [],
                held_goal_count=1 if scheduled else 0,
                goal_checklist_projects=roster if scheduled else [],
                goal_checklist=[{"goal_id": "fixture-goal", "project_id": beta, "project_name": "Beta fixture", "session_id": "checkins-goal-chat", "title": "Sample parser fixture", "objective": "Continue parser research", "status": "running", "revision": 2, "review": {"verdict": "action_taken", "evidence": "Core reports parser step 4 running.", "next_step": "Verify the next turn."}}] if scheduled else [],
            ))
    finally:
        await close_store_resources([store])

asyncio.run(seed())
`, core.dataDir, alpha, beta], { cwd: repository, encoding: "utf8", env: { ...process.env, PYTHONPATH: [path.join(repository, "src"), process.env.PYTHONPATH].filter(Boolean).join(path.delimiter) } });
  expect(seeded.status, `${seeded.stdout}\n${seeded.stderr}`).toBe(0);
}

test("Butler check-ins list finished checks across projects on production LAN Core", async ({ page }, testInfo) => {
  test.setTimeout(240_000);
  let core: TestCore | undefined;
  await withOwnedCleanup(async () => {
    core = await startCore();
    const api = await playwrightRequest.newContext({ baseURL: `${core.origin}/api/v1/`, extraHTTPHeaders: { Authorization: `Bearer ${core.token}` } });
    try {
      await waitForCoreApi(api, 90_000);
      const project = async (name: string) => {
        const response = await coreMutation(api, "post", "engagements", { name, status: "active", metadata: {} });
        expect(response.ok(), await response.text()).toBe(true);
        return (await response.json() as { id: string }).id;
      };
      const alpha = await project("Alpha fixture");
      const beta = await project("Beta fixture");
      seedChecks(core, alpha, beta);
      type Read = { items: Array<{ id: string }>; counts: Record<string, number> };
      await expect.poll(async () => ((await (await api.get("butler/check-ins")).json()) as Read).items.map(item => item.id), { timeout: 30_000 })
        .toEqual(["checkins-needs", "checkins-wide", "checkins-fixed", "checkins-unsure"]);

      // The page is the production bundle Core serves.
      const build = await (await page.request.get(`${core.origin}/web-build.json`)).json() as { assets: Record<string, string> };
      const entry = Object.keys(build.assets).find(asset => asset.startsWith("assets/index-") && asset.endsWith(".js"));
      expect(entry).toBeTruthy();
      expect(createHash("sha256").update(await (await page.request.get(`${core.origin}/${entry}`)).body()).digest("hex")).toBe(build.assets[entry!]);

      await page.addInitScript(id => localStorage.setItem("nebula.engagement", id), alpha);
      await pairBrowser(page, core, "Butler check-ins LAN browser");
      await page.goto(`${core.origin}/butler?project=${alpha}`);
      const phone = (page.viewportSize()?.width ?? 1440) < 700;
      const tab = phone
        ? page.getByRole("tablist", { name: "Butler mode" }).getByRole("tab", { name: /^Check-ins/ })
        : page.getByRole("navigation", { name: "Butler sections" }).getByRole("button", { name: /^Check-ins/ });
      // The badge counts checks from the last 24 hours that need the operator.
      await expect(tab).toHaveText(/Check-ins\s*1$/, { timeout: 30_000 });
      if (phone) {
        // Each tab label stays on one line, and at 390 px and wider every tab fits without scrolling.
        const tabs = page.getByRole("tablist", { name: "Butler mode" });
        expect((await tab.boundingBox())!.height).toBeLessThan(60);
        if (page.viewportSize()!.width >= 390) expect(await tabs.evaluate(element => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
      }
      await tab.click();
      await expect(page).toHaveURL(/section=checkins/);

      const pane = page.getByRole("region", { name: "Check-ins" });
      const rows = pane.getByRole("button", { name: /Nebula-wide · |fixture · |host command stalled|subagent failed twice/ });
      await expect(rows).toHaveCount(4, { timeout: 30_000 });
      const running = pane.getByRole("region", { name: "Live scheduled check" });
      await expect(running).toContainText("Scheduled check running");
      const timer = running.getByRole("timer", { name: "Elapsed time" });
      const firstElapsed = await timer.textContent();
      await expect(timer).not.toHaveText(firstElapsed!);
      const openRunning = running.getByRole("button", { name: "Open running check chat" });
      expect((await openRunning.boundingBox())!.height).toBeGreaterThanOrEqual(44);
      await openRunning.focus();
      await openRunning.press("Enter");
      const livePopup = page.getByRole("dialog", { name: "Chat: Scheduled Butler check" });
      await expect(livePopup).toBeVisible();
      await livePopup.getByRole("button", { name: "Close chat" }).click();
      await expect(livePopup).toBeHidden();
      await expect(rows.nth(0)).toContainText('Beta fixture · goal "Sample parser fixture" blocked');
      await expect(rows.nth(0)).toContainText("Needs you");
      await expect(rows.nth(1)).toContainText("Nebula-wide · scheduled goal coverage");
      await expect(rows.nth(2)).toContainText("Alpha fixture · host command stalled");
      await expect(pane.getByRole("heading", { name: /^Today/ })).toBeVisible();
      // No row is wider than the viewport.
      const width = page.viewportSize()!.width;
      for (const index of [0, 1, 2, 3]) {
        const box = await rows.nth(index).boundingBox();
        expect(box && box.x >= 0 && box.x + box.width <= width + 1, `row ${index} fits ${width}px`).toBe(true);
      }
      await page.screenshot({ path: testInfo.outputPath("check-ins.png") });
      await testInfo.attach("check-ins", { path: testInfo.outputPath("check-ins.png"), contentType: "image/png" });

      // The result filter asks Core again.
      await pane.getByRole("button", { name: /^Uncertain\s*1$/ }).click();
      await expect(rows).toHaveCount(1);
      await expect(rows.first()).toContainText("subagent failed twice");
      await expect(running).toBeVisible();
      await pane.getByRole("button", { name: /^All\s*4$/ }).click();
      await expect(rows).toHaveCount(4);

      // A row expands to Butler's reply and opens the check chat.
      await rows.nth(0).click();
      await expect(rows.nth(0)).toHaveAttribute("aria-expanded", "true");
      await expect(pane.getByText("Approve or deny it in the chat.")).toBeVisible();
      await expect(pane.getByText("Core: The main agent replied after this check closed.")).toBeVisible();
      await expect(pane.getByRole("button", { name: "Open Sample parser fixture" })).toBeVisible();
      await page.screenshot({ path: testInfo.outputPath("check-in-expanded.png") });
      await testInfo.attach("check-in-expanded", { path: testInfo.outputPath("check-in-expanded.png"), contentType: "image/png" });
      await pane.getByRole("button", { name: "Open check chat" }).click();
      const popup = page.getByRole("dialog", { name: /^Chat: Butler check · goal "Sample parser fixture" blocked/ });
      await expect(popup).toBeVisible({ timeout: 30_000 });
      await popup.getByRole("button", { name: "Close chat" }).click();
      await expect(popup).toBeHidden();

      await expect(pane.getByRole("region", { name: "Project roster" })).toHaveCount(0);
      await rows.nth(1).click();
      const coverage = pane.getByRole("region", { name: "Project roster" });
      await expect(coverage.getByText(/2 projects on roster/)).toHaveText(/1 of 1 goals assessed.*1 held excluded/);
      const idle = coverage.locator("summary").filter({ hasText: "No eligible goals" });
      await expect(idle).toContainText("1 project");
      expect((await idle.boundingBox())!.height).toBeGreaterThanOrEqual(44);
      await expect(coverage.getByText("Alpha idle at check time")).toBeHidden();
      await idle.focus();
      await idle.press("Enter");
      await expect(coverage.getByText("Alpha idle at check time")).toBeVisible();
      await coverage.locator("summary").filter({ hasText: "Beta fixture" }).click();
      await expect(coverage.getByText("Goal ID: fixture-goal · running at snapshot")).toBeVisible();
      await expect(coverage.getByText("Core reports parser step 4 running.")).toBeVisible();
      await expect(coverage.getByRole("button", { name: "Open goal chat" })).toBeVisible();
      expect(await coverage.evaluate(element => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
      const accessibility = await new AxeBuilder({ page }).include('[aria-label="Project roster"]').include('[aria-label="Live scheduled check"]').analyze();
      expect(accessibility.violations).toEqual([]);
      await coverage.screenshot({ path: testInfo.outputPath("check-in-project-roster.png") });
      await testInfo.attach("check-in-project-roster", { path: testInfo.outputPath("check-in-project-roster.png"), contentType: "image/png" });

      // The URL reopens the section, and the saved roster can be read again.
      await page.reload();
      await expect(running).toBeVisible();
      await expect(timer).toHaveText(/^[4-9]:\d{2} elapsed$/);
      await expect(pane.getByRole("button", { name: /host command stalled/ })).toBeVisible({ timeout: 30_000 });
      await rows.nth(1).click();
      await idle.click();
      await expect(coverage.getByText("Alpha idle at check time")).toBeVisible();
    } finally {
      await api.dispose();
    }
  }, [{ name: "Butler check-ins fixture Core", dispose: async () => { if (core) await stopCore(core); } }]);
});
