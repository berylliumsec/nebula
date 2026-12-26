import { expect, test } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";

for (const vendor of ["grok_acp", "codex_app_server"]) {
  test(`${vendor} thinking episodes remain discoverable and readable after reload`, async ({ page, request }, info) => {
    const origin = `http://127.0.0.1:${new URL(String(info.project.use.baseURL)).port}`;
    const pairing = await (await request.post(`${origin}/api/v1/auth/pairings`, { headers: { Authorization: "Bearer model-test-token" }, data: { name: "Thinking test" } })).json();
    await page.goto(`/#pair=${encodeURIComponent(pairing.secret)}&code=${encodeURIComponent(pairing.confirmation_code)}`);
    await page.getByLabel("Device name").fill("Thinking test");
    await page.getByRole("button", { name: "Pair device", exact: true }).click();
    await expect(page.locator(".pairing-gate")).toHaveCount(0, {timeout: 20_000});
    await page.goto(`/projects/thinking-project/workbench?view=chat&session=${vendor}-chat`);
    const openThinking = async () => {
      await expect(page.getByText("Saved final response for " + vendor)).toBeVisible();
      if (vendor === "grok_acp") {
        await expect(page.getByText("A public progress update.", {exact: true})).toHaveCount(0);
        await expect(page.getByText("Recorded work before the operator stopped.", {exact: true})).toHaveCount(0);
        await expect(page.getByRole("status").filter({hasText: /^Stopped$/})).toBeVisible();
        await expect(page.getByText("A partial answer retained after stopping.", {exact: true})).toBeVisible();
        await expect(page.getByText("Reference: pending local diagnostic")).toHaveCount(0);
        const transcript = await page.locator(".chat-message").allTextContents();
        expect(transcript.findIndex(text => text.includes("A partial answer retained"))).toBeLessThan(transcript.findIndex(text => text.includes("My next message")));
      }
      // Saved thinking lives in the turn's work block, collapsed until opened.
      const work = page.locator(".chat-message.assistant").filter({ hasText: "Saved final response for " + vendor }).getByRole("region", { name: /^Work summary/ });
      const header = work.locator(".work-header");
      await expect(header).toHaveAttribute("aria-expanded", "false");
      await expect(header).toContainText(vendor === "grok_acp" ? "6 thoughts" : "5 thoughts");
      if (info.project.use.hasTouch) await header.tap();
      else { await header.focus(); await header.press("Enter"); }
      await expect(header).toHaveAttribute("aria-expanded", "true");
      const rows = work.getByRole("list", { name: "Work, oldest first" }).locator(":scope > li.work-thought");
      await expect(rows).toHaveCount(vendor === "grok_acp" ? 6 : 5);
      for (const marker of ["First thinking episode from ", "Second thinking episode from "]) {
        await expect(rows.filter({ has: page.getByText(marker + vendor, { exact: true }) })).toBeVisible();
      }
      // A final summary that differs from what streamed keeps the streamed text inspectable.
      const changed = rows.filter({ has: page.getByText("Completed summary for " + vendor, {exact: true}) });
      await changed.getByText("Earlier streamed summary", {exact: true}).click();
      const earlier = changed.locator(".work-earlier-thought .harness-reasoning-summary");
      await expect(earlier).toHaveText("Long public text. ".repeat(5000) + "PRESERVED TAIL");
      await earlier.focus();
      await earlier.press("End");
      await expect.poll(() => earlier.evaluate(node => node.scrollTop > 0)).toBe(true);
      // An episode the harness kept private still reads as a thought, marked hidden.
      const absent = rows.filter({has: page.getByText("The model did not share its thinking text for this step.", {exact: true})});
      await expect(absent).toHaveCount(1);
      await expect(absent.locator(".work-tag")).toHaveText("hidden");
      const historical = rows.filter({has: page.getByText("Historical saved text…[truncated]", {exact: true})});
      await expect(historical.getByText("This saved thinking text was shortened. The omitted text is unavailable.", {exact: true})).toBeVisible();
      if (vendor === "grok_acp") {
        const long = rows.filter({has: page.getByText(/^Long thinking /)});
        expect(await long.locator(".work-thought-text .harness-reasoning-summary").textContent()).toBe("Long thinking " + "x".repeat(39986) + "y".repeat(40000));
        await long.getByRole("button", { name: "Show all" }).click();
        await expect(long.getByRole("button", { name: "Show less" })).toHaveAttribute("aria-expanded", "true");
        const commentary = work.locator(".work-row.work-update").filter({has: page.getByText("A public progress update.", {exact: true})});
        await expect(commentary).toBeVisible();
        const stopped = page.locator(".chat-message.assistant").filter({hasText: "A partial answer retained after stopping."});
        const stoppedHeader = stopped.locator(".work-header");
        await expect(stoppedHeader).toContainText("Stopped");
        if (info.project.use.hasTouch) await stoppedHeader.tap();
        else await stoppedHeader.click();
        const recorded = stopped.locator(".work-row.work-update").filter({hasText: "Recorded work before the operator stopped."});
        await expect(recorded.getByRole("paragraph").filter({hasText: "Recorded work before the operator stopped."})).toBeVisible();
      }
      return rows;
    };
    await openThinking();
    expect((await new AxeBuilder({ page }).include(".work-block").analyze()).violations).toEqual([]);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
    await page.screenshot({ path: info.outputPath(`${vendor}-thinking.png`), fullPage: true });
    await page.reload();
    await openThinking();
  });
}

test("codex_app_server thinking episodes remain visible without public summaries after reload", async ({ page, request }, info) => {
  const origin = `http://127.0.0.1:${new URL(String(info.project.use.baseURL)).port}`;
  const pairing = await (await request.post(`${origin}/api/v1/auth/pairings`, { headers: { Authorization: "Bearer model-test-token" }, data: { name: "No-summary thinking test" } })).json();
  await page.goto(`/#pair=${encodeURIComponent(pairing.secret)}&code=${encodeURIComponent(pairing.confirmation_code)}`);
  await page.getByLabel("Device name").fill("No-summary thinking test");
  await page.getByRole("button", { name: "Pair device", exact: true }).click();
  await expect(page.locator(".pairing-gate")).toHaveCount(0, { timeout: 20_000 });

  const openThinking = async () => {
    await expect(page.getByText("Saved answer with no public thinking summary.")).toBeVisible();
    const work = page.getByRole("region", { name: /^Work summary/ });
    await expect(work.locator(".work-header")).toContainText("1 thought · 1 update");
    await work.locator(".work-header").click();
    // The private episode is still a visible thought, marked hidden, beside the public update.
    const thought = work.locator(".work-row.work-thought");
    await expect(thought).toHaveCount(1);
    await expect(thought.locator(".work-tag")).toHaveText("hidden");
    await expect(thought).toContainText("The model did not share its thinking text for this step.");
    const commentary = work.locator(".work-row.work-update", { hasText: "Checked the public result while Codex kept reasoning private." });
    await expect(commentary).toBeVisible();
    expect((await new AxeBuilder({ page }).include(".work-block").analyze()).violations).toEqual([]);
  };

  const openSnapshot = async () => {
    if (await page.evaluate(() => matchMedia("(hover: hover) and (pointer: fine)").matches)) {
      await page.locator("form.chat-composer").hover();
    }
    await page.getByRole("button", { name: "Project Snapshot", exact: true }).click();
  };
  await page.goto("/projects/thinking-project/workbench?view=chat&session=codex-no-summary-chat");
  await openThinking();
  const [item] = await (await request.get(`${origin}/api/v1/engagements/thinking-child-project/work`, { headers: { Authorization: "Bearer model-test-token" } })).json();
  const [currentUpdate] = await (await request.get(`${origin}/api/v1/engagements/thinking-child-project/work/${item.id}/updates`, { headers: { Authorization: "Bearer model-test-token" } })).json();
  await openSnapshot();
  const progress = page.getByRole("region", { name: "Current progress" });
  await expect(progress).toContainText(currentUpdate.summary);
  await expect(progress).toContainText(`Next: ${currentUpdate.next_step}`);
  await expect(progress.getByRole("link", { name: "Open work item" })).toHaveAttribute("href", `/projects/thinking-child-project/work/${item.id}`);
  await expect(progress.getByRole("link", { name: "Open conversation" })).toHaveAttribute("href", "/projects/thinking-project/workbench?view=chat&session=codex-no-summary-chat");
  const newSummary = `The next task is now saved in Work (${info.project.name}).`;
  const saved = await request.post(`${origin}/api/v1/engagements/thinking-child-project/work/${item.id}/updates`, {
    headers: { Authorization: "Bearer model-test-token" },
    data: { summary: newSummary, next_step: "Verify the remaining join.", status: "review" },
  });
  expect(saved.ok()).toBe(true);
  await expect(progress).toContainText(newSummary);
  await page.reload();
  await openThinking();
  await openSnapshot();
  await expect(page.getByRole("region", { name: "Current progress" })).toContainText(newSummary);
});


test("expanded review queue can scroll to its last action without clipping", async ({page, request}, info) => {
  const origin = `http://127.0.0.1:${new URL(String(info.project.use.baseURL)).port}`;
  const pairing = await (await request.post(`${origin}/api/v1/auth/pairings`, {headers: {Authorization: "Bearer model-test-token"}, data: {name: "Queue scroll test"}})).json();
  await page.goto(`/#pair=${encodeURIComponent(pairing.secret)}&code=${encodeURIComponent(pairing.confirmation_code)}`);
  await page.getByLabel("Device name").fill("Queue scroll test");
  await page.getByRole("button", {name: "Pair device", exact: true}).click();
  await expect(page.getByRole("button", {name: /Nebula Core (ready|degraded)/})).toBeVisible({timeout: 20000});
  await page.goto("/projects/thinking-project/workbench?view=chat&session=queue-chat");
  const queue = page.getByRole("region", {name: "Core follow-up queue"});
  await expect(queue.locator("button[aria-expanded]")).toHaveAttribute("aria-expanded", "true");
  const list = queue.locator("ol");
  await list.scrollIntoViewIfNeeded();
  await list.evaluate(element => {element.scrollTop = element.scrollHeight;});
  const remove = queue.getByRole("button", {name: /^Remove queued message \d+$/}).last();
  await expect(remove).toBeInViewport({ratio: 1});
  expect(await remove.evaluate(element => {
    const rect = element.getBoundingClientRect();
    return element.contains(document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2));
  })).toBe(true);
  await queue.getByRole("button", {name: "Edit queued message 1"}).click();
  await queue.getByLabel("Edit queued text").focus();
  await queue.getByRole("button", {name: "Cancel", exact: true}).click();
  await expect(queue.getByLabel("Edit queued text")).toHaveCount(0);
  expect((await new AxeBuilder({page}).include(".queued-messages").analyze()).violations).toEqual([]);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  await page.screenshot({path: info.outputPath("queue-scroll.png"), fullPage: true});
});
