import { expect, test } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";

test("saved workspace failure retains identity and queue stays inside composer", async ({ page, request }, info) => {
  const origin = `http://127.0.0.1:${new URL(String(info.project.use.baseURL)).port}`;
  const pairing = await (await request.post(`${origin}/api/v1/auth/pairings`, { headers: { Authorization: "Bearer model-test-token" }, data: { name: "Workspace recovery test" } })).json();
  await page.goto(`/#pair=${encodeURIComponent(pairing.secret)}&code=${encodeURIComponent(pairing.confirmation_code)}`);
  await page.getByLabel("Device name").fill("Workspace recovery test");
  await page.getByRole("button", { name: "Pair device", exact: true }).click();
  await expect(page.getByRole("button", { name: /Nebula Core (ready|degraded)/ })).toBeVisible({ timeout: 20000 });
  await page.goto("/projects/recovery-project/workbench?view=chat&session=recovery-chat");
  await expect(page.getByText("Saved response after partial workspace searches.")).toBeVisible();
  const queue = page.locator(".chat-composer .queued-messages");
  await expect(queue).toBeVisible();
  const toggle = queue.locator("button[aria-expanded]");
  await expect(queue.getByRole("button", { name: "Edit queued message 1" })).toBeVisible();
  if (!info.project.use.hasTouch) await page.locator(".chat-composer").hover();
  await toggle.click();
  await expect(toggle).toHaveAttribute("aria-expanded", "false");
  expect((await queue.boundingBox())!.height).toBeLessThanOrEqual(52);
  const work = page.getByRole("region", { name: /^Work summary/ });
  // The failed search stays visible while the work block is collapsed.
  const failed = work.getByRole("list", { name: "Failed actions" });
  await expect(failed.getByText("Workspace search", { exact: true })).toBeVisible();
  const header = work.locator(".work-header");
  expect((await header.boundingBox())!.height).toBeGreaterThanOrEqual(44);
  await header.click();
  await expect(header).toHaveAttribute("aria-expanded", "true");
  await expect(failed).toHaveCount(0);
  const timeline = work.getByRole("list", { name: "Work, oldest first" });
  await expect(timeline.locator(":scope > li")).toHaveCount(1);
  await expect(timeline.getByText("Workspace search", { exact: true })).toBeVisible();
  const failure = timeline.locator(":scope > li.work-action.status-failed details.work-action-details");
  await expect(failure).not.toHaveAttribute("open");
  const failureToggle = failure.locator(":scope > summary");
  // Touch devices get a 44px row; a fine pointer gets the compact row.
  if (info.project.use.hasTouch) expect((await failureToggle.boundingBox())!.height).toBeGreaterThanOrEqual(44);
  if (info.project.use.hasTouch) await failureToggle.tap();
  else { await failureToggle.focus(); await failureToggle.press("Enter"); }
  await expect(failure).toHaveAttribute("open", "");
  await expect(failure.getByText(/search deadline exceeded/).filter({ visible: true }).first()).toBeVisible();
  await failureToggle.click();
  await expect(failure).not.toHaveAttribute("open");
  expect((await new AxeBuilder({ page }).include(".work-block").analyze()).violations).toEqual([]);
  await page.reload();
  await expect(queue).toBeVisible();
  await expect(queue.locator("details")).not.toHaveAttribute("open");
  await expect(failed.getByText("Workspace search", { exact: true })).toBeVisible();
  await header.click();
  await expect(timeline.locator(":scope > li")).toHaveCount(1);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  expect((await new AxeBuilder({ page }).include(".chat-composer").analyze()).violations).toEqual([]);
  await page.screenshot({ path: info.outputPath("compact-queue-and-error.png"), fullPage: true });
});
