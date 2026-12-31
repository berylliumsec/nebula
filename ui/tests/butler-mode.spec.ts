import AxeBuilder from "@axe-core/playwright";
import { createHash } from "node:crypto";
import { spawn, spawnSync, type ChildProcessWithoutNullStreams } from "node:child_process";
import { existsSync } from "node:fs";
import { mkdir, mkdtemp, readFile, readdir, writeFile } from "node:fs/promises";
import { createServer, type Server } from "node:http";
import type { AddressInfo } from "node:net";
import { networkInterfaces, tmpdir } from "node:os";
import path from "node:path";
import { expect, request as playwrightRequest, test, type Page } from "@playwright/test";
import { coreMutation, removeCoreData, waitForCoreApi } from "./fixtures/core-api";
import { removeCoreSockets, stopCoreWorkers } from "./fixtures/core-harness";
import { withOwnedCleanup } from "./fixtures/owned-cleanup";

/*
 * Butler mode on a production-built LAN Core: a status board of every
 * project's goal chats, in Active, Idle and Completed sections, beside
 * parallel Butler threads. Two threads answer at the same time; a thread
 * survives a reload through its URL; "Ask Butler about this" starts a thread
 * in the card's project; Stop on a card ends the chat's response, which
 * pauses its goal, and the board moves it to Idle once Core reports it.
 * A ticked idle card and Resume all idle resume it through Core again.
 */

interface TestCore {
  process: ChildProcessWithoutNullStreams;
  dataDir: string;
  origin: string;
  token: string;
  output?: () => string;
}

interface ModelStub {
  origin: string;
  server: Server;
}


function localNetworkIpv4(): string {
  for (const addresses of Object.values(networkInterfaces())) {
    for (const address of addresses ?? []) {
      if (address.family === "IPv4" && !address.internal) return address.address;
    }
  }
  throw new Error("A non-loopback IPv4 address is required for LAN acceptance.");
}

async function startCore(): Promise<TestCore> {
  const repository = path.resolve(import.meta.dirname, "../..");
  const common = spawnSync("git", ["-C", repository, "rev-parse", "--path-format=absolute", "--git-common-dir"], { encoding: "utf8" }).stdout.trim();
  const candidates = [
    process.env.NEBULA_TEST_CORE_BIN,
    process.env.NEBULA_CORE_BINARY,
    path.join(repository, ".venv/bin/nebula-core"),
    common ? path.join(path.dirname(common), ".venv/bin/nebula-core") : undefined,
  ].filter((value): value is string => Boolean(value));
  const binary = candidates.find(existsSync);
  if (!binary) throw new Error("No Nebula Core test binary is available.");
  const dataDir = await mkdtemp(path.join(tmpdir(), "nebula-butler-mode-core-"));
  const token = "butler-mode-test-administration-token";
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
    const inspect = (chunk: Buffer) => {
      output += chunk.toString("utf8");
      const port = output.match(/"url"\s*:\s*"http:\/\/[^:\"]+:(\d+)"/);
      if (port) {
        clearTimeout(timeout);
        resolve(`http://${localNetworkIpv4()}:${port[1]}`);
      }
    };
    child.stdout.on("data", inspect);
    child.stderr.on("data", (chunk) => { output += chunk.toString("utf8"); });
    child.once("exit", (code) => {
      clearTimeout(timeout);
      reject(new Error(`Real Core exited with ${code}.\n${output}`));
    });
  }).catch(error => withOwnedCleanup(async () => { throw error; }, [
    {name: "failed Butler mode fixture Core", dispose: () => stopCore({process: child, dataDir, origin: "", token, output: () => output})},
  ]));
  return { process: child, dataDir, origin, token, output: () => output };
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
  const evidence = process.env.NEBULA_TEST_CORE_EVIDENCE_DIR;
  if (evidence) {
    const directory = path.join(evidence, path.basename(core.dataDir));
    await mkdir(directory, {recursive: true});
    const scrub = (value: string) => value.replaceAll(core.token, "<synthetic-token>");
    await writeFile(path.join(directory, "fixture-output.log"), scrub(core.output?.() ?? ""));
    const logs = path.join(core.dataDir, "logs");
    for (const name of await readdir(logs).catch(() => [] as string[])) {
      if (name.endsWith(".log")) await writeFile(path.join(directory, name), scrub(await readFile(path.join(logs, name), "utf8")));
    }
  }
  await removeCoreData(core.dataDir);
}

const PROMPTS = {
  held: "THREAD-A Which chats need me right now?",
  quick: "THREAD-B Summarize this week's results.",
  about: "Is it stuck?",
  work: "HOLD-WORK Fuzz the parser.",
};

/** A long first message: a long transcript once pushed the popup off-screen. */
const WORK_LOG = Array.from({length: 120}, (_, index) => `Crash ${index + 1}: parser rejected input at offset ${index * 64}.`).join("\n");

const ANSWERS = {
  held: "Nothing needs you right now.",
  quick: "Two confirmed results this week.",
  about: "Fuzz parser is still running.",
};

/** A status table like Butler's real Work summaries: long item names beside short status and date columns. */
const RESULTS_TABLE = `| Item | Status | Last update |
| --- | --- | --- |
| Sample parser fixture: long synthetic description of a fuzzing target and its harness (\`a1b2c3d4\`) | review | Nov 26 |
| Sample upload form: retry handling (\`e5f6a7b8\`) | in progress | no updates since created Nov 24 |
| Sample report draft: wording pass for the summary section (\`c9d0e1f2\`) | in progress | Nov 22 |`;

/**
 * OpenAI-compatible local model. The held thread and the ordinary chat wait
 * for their release; every other prompt answers at once.
 */
async function startModelStub(holdThread: Promise<void>, holdWork: Promise<void>,
  answerQuestion?: (prompt: string) => Promise<string | undefined>,
  toolForQuestion?: (prompt: string, toolReplies: unknown[]) => { name: string; arguments: Record<string, unknown> } | undefined,
): Promise<ModelStub & {prompts: () => string[]}> {
  const prompts: string[] = [];
  const completion = (message: Record<string, unknown>, finish: string) => JSON.stringify({
    id: "chatcmpl-butler-mode", object: "chat.completion", created: 1, model: "security-model",
    choices: [{index: 0, message: {role: "assistant", ...message}, finish_reason: finish}],
    usage: {prompt_tokens: 12, completion_tokens: 4, total_tokens: 16},
  });
  const call = (name: string, args: Record<string, unknown>) => completion({content: null, tool_calls: [{
    id: `call-${name}-${Date.now()}`, type: "function", function: {name, arguments: JSON.stringify(args)},
  }]}, "tool_calls");
  const server = createServer(async (request, response) => {
    response.setHeader("Content-Type", "application/json");
    if (request.method === "GET" && request.url === "/v1/models") {
      response.end(JSON.stringify({object: "list", data: [{id: "security-model", object: "model", created: 1, owned_by: "local-acceptance"}]}));
      return;
    }
    if (request.method !== "POST" || request.url !== "/v1/chat/completions") {
      response.statusCode = 404;
      response.end(JSON.stringify({error: "not found"}));
      return;
    }
    const chunks: Buffer[] = [];
    for await (const chunk of request) chunks.push(Buffer.from(chunk));
    const body = JSON.parse(Buffer.concat(chunks).toString("utf8")) as Record<string, unknown>;
    const tools = Array.isArray(body.tools) ? body.tools as Array<{function?: {name?: string; parameters?: {properties?: {nonce?: {enum?: string[]}}}}}> : [];
    const nonce = tools.find(tool => tool.function?.name === "nebula_capability_probe")?.function?.parameters?.properties?.nonce?.enum?.[0];
    if (nonce) {
      response.end(call("nebula_capability_probe", {nonce}));
      return;
    }
    const messages = Array.isArray(body.messages) ? body.messages as Array<{role?: string; content?: unknown}> : [];
    const texts = messages.map(message => typeof message.content === "string" ? message.content : JSON.stringify(message.content ?? ""));
    if (texts.some(text => text.includes("Name this conversation from its first exchange"))) {
      response.end(completion({content: texts.some(text => text.includes(PROMPTS.work)) ? "Fuzz parser"
        // Without a usable name Core keeps the question as the thread's title.
        : texts.some(text => text.includes("THREAD-") || text.includes(PROMPTS.about)) ? "" : "Synthetic chat"}, "stop"));
      return;
    }
    const synthesis = body.tool_choice === "none";
    const lastUser = messages.map(message => message.role).lastIndexOf("user");
    const prompt = String(messages[lastUser]?.content ?? "");
    const toolReplies = messages.slice(lastUser + 1).filter(message => message.role === "tool").length;
    if (!synthesis && toolReplies === 0) prompts.push(prompt);
    if (prompt.includes(PROMPTS.held)) await holdThread;
    if (prompt.includes(PROMPTS.work)) await holdWork;
    const requested = synthesis ? undefined : toolForQuestion?.(prompt,
      messages.slice(lastUser + 1).filter(message => message.role === "tool").map(message => message.content));
    if (requested && tools.some(tool => tool.function?.name === requested.name)) {
      response.end(call(requested.name, requested.arguments));
      return;
    }
    const finish = tools.map(tool => tool.function?.name ?? "").find(name => name.startsWith("finish_response"));
    if (!synthesis && finish) {
      response.end(call(finish, {}));
      return;
    }
    const customAnswer = await answerQuestion?.(prompt);
    response.end(completion({content: customAnswer ?? (prompt.includes(PROMPTS.held) ? ANSWERS.held
      : prompt.includes(PROMPTS.quick) ? `${ANSWERS.quick}\n\n${RESULTS_TABLE}`
      : prompt.includes(PROMPTS.about) ? ANSWERS.about : "Done.")}, "stop"));
  });
  await new Promise<void>((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => resolve());
  });
  return {origin: `http://127.0.0.1:${(server.address() as AddressInfo).port}`, server, prompts: () => prompts};
}

async function stopModelStub(stub: ModelStub): Promise<void> {
  stub.server.closeAllConnections();
  await new Promise<void>((resolve, reject) => stub.server.close(error => error ? reject(error) : resolve()));
}

async function pairBrowser(page: Page, core: TestCore, name: string): Promise<void> {
  const pairingApi = await playwrightRequest.newContext({baseURL: `http://127.0.0.1:${new URL(core.origin).port}/api/v1/`, extraHTTPHeaders: {Authorization: `Bearer ${core.token}`}});
  const pairingResponse = await coreMutation(pairingApi, "post", "auth/pairings", {name});
  expect(pairingResponse.ok(), await pairingResponse.text()).toBe(true);
  const pairing = await pairingResponse.json() as {secret: string; confirmation_code: string};
  await pairingApi.dispose();
  await page.goto(`${core.origin}/#pair=${encodeURIComponent(pairing.secret)}&code=${encodeURIComponent(pairing.confirmation_code)}`);
  await page.getByLabel("Device name").fill(name);
  // Pairing clears the fragment before submit; await the replacement document.
  await page.getByRole("button", {name: "Pair device"}).click();
  await expect(page).toHaveURL(`${core.origin}/`, {timeout: 20_000});
  await expect(page.locator(".app-shell")).toBeVisible({timeout: 20_000});
}

async function openButler(page: Page): Promise<void> {
  await expect(page.locator(".app-shell")).toBeVisible();
  const assistant = page.getByRole("dialog", {name: "Butler", exact: true});
  if (await assistant.isVisible()) return;
  const launcherName = /^(Open|Show) Butler(?:;|$)/;
  const mobileLauncher = page.getByRole("navigation", {name: "Mobile operator navigation"}).getByRole("button", {name: launcherName});
  const launcher = page.getByRole("button", {name: launcherName}).first();
  const topMenu = page.getByRole("button", {name: "Open top menu"});
  await expect.poll(async () => await assistant.isVisible() || await mobileLauncher.isVisible()
    || await launcher.isVisible() || await topMenu.isVisible()).toBe(true);
  if (await assistant.isVisible()) return;
  if (await mobileLauncher.isVisible()) {
    await mobileLauncher.click();
    return;
  }
  if (!await launcher.isVisible()) {
    await topMenu.focus();
    await expect(launcher).toBeVisible();
  }
  // Quiet Lens gives its contour pointer events while it has keyboard focus.
  await launcher.focus();
  await launcher.click();
}


/** On a phone the board and threads are tabs; on a desktop both are visible. */
async function showThreads(page: Page): Promise<void> {
  const tab = page.getByRole("tab", {name: /^Threads/});
  if (await tab.isVisible()) await tab.click();
}

async function showBoard(page: Page): Promise<void> {
  const tab = page.getByRole("tab", {name: /^Board/});
  if (await tab.isVisible()) await tab.click();
}

/** A phone folds the board's Group, Stage, Hold and Resume controls behind one button. */
async function openBoardTools(page: Page): Promise<void> {
  const tools = page.getByRole("button", {name: "Board tools"});
  if (await tools.isVisible() && await tools.getAttribute("aria-expanded") === "false") await tools.click();
}

/** A phone keeps the selection bar to one row; the rest is under More actions. */
async function openSelectionActions(page: Page): Promise<void> {
  const more = page.getByRole("button", {name: "More actions"});
  if (await more.isVisible() && await more.getAttribute("aria-expanded") === "false") await more.click();
}

/** The model stub decides when chats wait here; other work on this computer must not queue them. */
async function ignoreHostLoad(api: APIRequestContext): Promise<void> {
  const pressureResponse = await api.get("host-pressure");
  expect(pressureResponse.ok(), await pressureResponse.text()).toBe(true);
  const pressure = await pressureResponse.json() as {host_id: string; revision: number; saved_thresholds: Record<string, number>};
  const ungated = await coreMutation(api, "put", "host-pressure", {host_id: pressure.host_id, expected_revision: pressure.revision,
    thresholds: Object.fromEntries(Object.keys(pressure.saved_thresholds).map(name => [name, 1]))});
  expect(ungated.ok(), await ungated.text()).toBe(true);
}

async function startThread(page: Page, prompt: string): Promise<void> {
  await showThreads(page);
  const rail = page.getByRole("navigation", {name: "Butler threads"});
  // On a phone an open thread covers the list that holds New.
  const back = page.getByRole("button", {name: "Back to threads"});
  if (await back.isVisible()) {
    await back.click();
    await expect(rail).toBeVisible();
  }
  const fresh = rail.getByRole("button", {name: "New", exact: true});
  if (await fresh.isVisible()) await fresh.click();
  const composer = page.getByRole("textbox", {name: "Message Butler"});
  await composer.fill(prompt);
  await composer.press("End");
  await page.getByRole("button", {name: "Start thread"}).click();
  // The message shows at once; Core reserves the thread behind it.
  await expect(composer).toHaveValue("", {timeout: 5_000});
  await expect(page.getByRole("log", {name: "Butler thread messages"}).getByText(prompt, {exact: true})).toBeVisible({timeout: 5_000});
}

test("assistant upgrade Butler mode runs parallel threads beside every project's chats on production LAN Core", async ({page}, testInfo) => {
  test.setTimeout(420_000);
  let releaseThread!: () => void;
  let releaseWork!: () => void;
  const holdThread = new Promise<void>(resolve => { releaseThread = resolve; });
  const holdWork = new Promise<void>(resolve => { releaseWork = resolve; });
  const stub = await startModelStub(holdThread, holdWork);
  let core: TestCore | undefined;
  let running: Promise<unknown> | undefined;
  await withOwnedCleanup(async () => {
    core = await startCore();
    const api = await playwrightRequest.newContext({baseURL: `${core.origin}/api/v1/`, extraHTTPHeaders: {Authorization: `Bearer ${core.token}`}});
    try {
      await waitForCoreApi(api, 90_000);
      const project = async (name: string) => {
        const response = await coreMutation(api, "post", "engagements", {name, status: "active", metadata: {}});
        expect(response.ok(), await response.text()).toBe(true);
        return (await response.json() as {id: string}).id;
      };
      const research = await project("Research fixture");
      const bounty = await project("Bounty fixture");
      const modelResponse = await coreMutation(api, "post", "providers", {name: "Butler mode model", provider_type: "vllm", endpoint: `${stub.origin}/v1`, enabled: true,
        is_local: true, model_allowlist: ["security-model"], privacy: {local_only: true, residency: [], permits_sensitive_data: false},
        metadata: {default_model: "security-model", options: {context_window: 32768}}});
      expect(modelResponse.ok(), await modelResponse.text()).toBe(true);
      const model = await modelResponse.json() as {id: string; revision: number};
      const verified = await coreMutation(api, "post", `providers/${model.id}/capabilities/verify`, {model: "security-model", expected_revision: model.revision});
      expect(verified.ok(), await verified.text()).toBe(true);
      // Each project's Butler conversation holds the settings its threads reuse.
      for (const projectId of [research, bounty]) {
        const butler = await coreMutation(api, "post", "chat/control-assistant/session", {engagement_id: projectId, backend: "provider", provider_id: model.id, model: "security-model"});
        expect(butler.ok(), await butler.text()).toBe(true);
      }
      await ignoreHostLoad(api);
      // The board lists goal chats only. In the other project: a goal chat
      // that keeps working until released, a goal Butler proposed (Idle), a
      // cancelled goal (Completed), and a plain chat without a goal.
      const goalChat = async (title: string, extra: Record<string, unknown> = {}) => {
        const created = await coreMutation(api, "post", "chat/goal-conversations", {engagement_id: bounty, backend: "provider", provider_id: model.id,
          model: "security-model", title, objective: `${title}: find a reproducible crash`, completion_criteria: ["A reproducible crash"], ...extra});
        expect(created.ok(), await created.text()).toBe(true);
        return (await created.json() as {session: {id: string}}).session.id;
      };
      const goalAction = async (sessionId: string, action: string) => {
        const goal = await (await api.get(`chat/sessions/${sessionId}/goal`)).json() as {revision: number};
        const written = await coreMutation(api, "post", `chat/sessions/${sessionId}/goal/actions`, {expected_revision: goal.revision, action});
        expect(written.ok(), await written.text()).toBe(true);
      };
      const workId = await goalChat("Fuzz parser");
      const proposalId = await goalChat("Triage crash logs", {proposed_by_butler: true});
      await goalAction(await goalChat("Dropped idea"), "cancel");
      const plain = await api.post("chat/completions", {headers: {"Idempotency-Key": `butler-mode-plain-${Date.now()}`}, timeout: 120_000, data: {
        engagement_id: bounty, provider_id: model.id, model: "security-model", tools_enabled: false, include_knowledge: false,
        allow_agent_messaging: false, messages: [{role: "user", content: "PLAIN chat without a goal"}], stream: false}});
      expect(plain.ok(), await plain.text()).toBe(true);
      const plainId = (await plain.json() as {session_id: string}).session_id;
      expect(plainId).toBeTruthy();
      running = api.post("chat/completions", {headers: {"Idempotency-Key": `butler-mode-work-${Date.now()}`}, timeout: 300_000, data: {
        engagement_id: bounty, session_id: workId, provider_id: model.id, model: "security-model", tools_enabled: false, include_knowledge: false,
        allow_agent_messaging: false, messages: [{role: "user", content: `${PROMPTS.work}\n${WORK_LOG}`}], stream: false}}).catch(error => error);
      type Activity = Array<{session_id: string; state: string; turn_id?: string | null}>;
      await expect.poll(async () => {
        const activity = await (await api.get(`chat/session-activity?engagement_id=${bounty}`)).json() as Activity;
        return activity.find(item => item.session_id === workId)?.state ?? "";
      }, {timeout: 90_000}).toBe("working");
      // The goal starts while its first response runs; Core adds no turn of its own.
      await goalAction(workId, "start");
      // The goal chat keeps the title it was created with.
      let workTitle = "";
      await expect.poll(async () => {
        workTitle = (await (await api.get(`chat-sessions/${workId}`)).json() as {title: string}).title;
        return workTitle;
      }, {timeout: 60_000}).toBe("Fuzz parser");
      const titlePattern = workTitle.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

      const build = await (await page.request.get(`${core.origin}/web-build.json`)).json() as {assets: Record<string, string>};
      const entry = Object.keys(build.assets).find(asset => asset.startsWith("assets/index-") && asset.endsWith(".js"));
      expect(entry).toBeTruthy();
      expect(createHash("sha256").update(await (await page.request.get(`${core.origin}/${entry}`)).body()).digest("hex")).toBe(build.assets[entry!]);

      await page.addInitScript(id => localStorage.setItem("nebula.engagement", id), research);
      await pairBrowser(page, core, "Butler mode LAN browser");
      await page.goto(`${core.origin}/projects/${research}/workbench?view=chat`);
      // Entry: the Butler launcher opens Butler mode.
      await openButler(page);
      await expect(page).toHaveURL(`${core.origin}/butler?project=${research}`);
      await expect(page.getByRole("heading", {name: "Butler", exact: true})).toBeVisible();
      // Every top-bar control stays inside the viewport, down to 320 px.
      const width = page.viewportSize()!.width;
      for (const control of [page.getByRole("button", {name: "Exit Butler mode"})]) {
        const box = await control.boundingBox();
        expect(box && box.x >= 0 && box.x + box.width <= width + 1, `${await control.getAttribute("aria-label")} fits ${width}px`).toBe(true);
      }

      // The board, grouped by project, shows the other project's goal chats in
      // Active, Idle and a collapsed Completed; the plain chat is not listed.
      await showBoard(page);
      const board = page.getByRole("region", {name: "Status board"});
      const card = board.getByRole("article", {name: `${workTitle}: Working, Active`});
      await expect(card).toBeVisible({timeout: 60_000});
      await expect(card).toContainText("Working");
      const bountyGroup = board.locator(`[data-project="${bounty}"]`);
      await expect(bountyGroup.getByRole("article", {name: `${workTitle}: Working, Active`})).toBeVisible();
      await expect(board.locator(`[data-project="${research}"]`)).toHaveCount(0);
      // Only the two open sections' goal chats show; the plain chat is not on the board.
      await expect(bountyGroup.getByRole("article")).toHaveCount(2);
      type Board = {counts: Record<string, number>; items: Array<{session_id: string; section: string}>};
      const boardRead = await (await api.get("butler/board")).json() as Board;
      expect(boardRead.counts).toEqual({active: 1, idle: 1, completed: 1});
      expect(boardRead.items.map(item => item.session_id)).not.toContain(plainId);
      const projectHead = bountyGroup.getByRole("button", {name: /^Bounty fixture/});
      for (const text of ["3 goals", "1 active", "1 idle", "1 completed"]) await expect(projectHead).toContainText(text);
      const sectionHead = (name: string) => bountyGroup.locator(`div[data-section="${name}"] > div > button`);
      await expect(sectionHead("active")).toHaveAttribute("aria-expanded", "true");
      await expect(sectionHead("active")).toContainText("Active1");
      await expect(sectionHead("idle")).toHaveAttribute("aria-expanded", "true");
      await expect(sectionHead("completed")).toHaveAttribute("aria-expanded", "false");
      await expect(sectionHead("completed")).toContainText("Completed1");
      const proposal = bountyGroup.getByRole("article", {name: "Triage crash logs: Proposed, Idle"});
      await expect(proposal).toContainText("Butler proposed this goal chat");
      const dropped = board.getByRole("article", {name: "Dropped idea: Cancelled, Completed"});
      await expect(dropped).toHaveCount(0);
      // Each section has its own dot: solid blue, a hollow amber ring, solid green (grey when cancelled).
      const dotStyle = (locator: ReturnType<Page["locator"]>) => locator.evaluate(element => {
        const style = getComputedStyle(element);
        return {section: element.getAttribute("data-section"), background: style.backgroundColor, border: style.borderTopWidth};
      });
      const activeDot = await dotStyle(card.locator("[data-section]").first());
      const idleDot = await dotStyle(proposal.locator("[data-section]").first());
      expect(activeDot.section).toBe("active");
      expect(idleDot.section).toBe("idle");
      expect(idleDot.border).toBe("2px");
      expect(idleDot.background).toBe("rgba(0, 0, 0, 0)");
      expect(activeDot.background).not.toBe(idleDot.background);
      // Opening Completed reads it from Core; this device remembers it across a reload.
      await sectionHead("completed").click();
      await expect(dropped).toBeVisible({timeout: 30_000});
      const cancelledDot = await dotStyle(dropped.locator("[data-section]").first());
      expect(cancelledDot.section).toBe("completed");
      expect(cancelledDot.background).not.toBe(activeDot.background);
      await page.reload();
      await showBoard(page);
      await expect(dropped).toBeVisible({timeout: 60_000});
      await expect(sectionHead("completed")).toHaveAttribute("aria-expanded", "true");
      await sectionHead("completed").click();
      await expect(dropped).toHaveCount(0);
      // The board's search sits beside Group and filters as the operator types.
      const boardSearch = board.getByRole("searchbox", {name: "Search projects and chats"});
      const searchBox = await boardSearch.boundingBox();
      expect(searchBox && searchBox.x >= 0 && searchBox.x + searchBox.width <= width + 1, `board search fits ${width}px`).toBe(true);
      await boardSearch.fill("bounty fix");
      await expect(card).toBeVisible();
      await expect(board.getByRole("status")).toContainText("in 1 project match");
      await boardSearch.fill("no such chat anywhere");
      await expect(card).toHaveCount(0);
      await expect(board.getByText("No goal chats match “no such chat anywhere”.")).toBeVisible();
      await board.getByRole("button", {name: "Clear search"}).click();
      await expect(card).toBeVisible();

      // Stage filter: with the working chat assigned a Recon item, Stage beside
      // Group lists Recon and No stage with counts, narrows the board through
      // Core, survives a reload on this device, and scopes the bulk actions.
      const bountyRevision = (await (await api.get(`engagements/${bounty}`)).json() as {revision: number}).revision;
      const stagesSaved = await coreMutation(api, "patch", `engagements/${bounty}/work/stages`, {stages: [{key: "recon", label: "Recon"}, {key: "lanes", label: "Lanes"}], expected_revision: bountyRevision});
      expect(stagesSaved.ok(), await stagesSaved.text()).toBe(true);
      const reconItem = await coreMutation(api, "post", `engagements/${bounty}/work`, {title: "Map the parser", stage: "recon", assignee_session_id: workId});
      expect(reconItem.ok(), await reconItem.text()).toBe(true);
      const reconItemId = (await reconItem.json() as {id: string}).id;
      const stagedCard = board.getByRole("article", {name: new RegExp(`^${titlePattern}: Working, Active, Work stage Recon`)});
      await expect(stagedCard).toBeVisible({timeout: 60_000});
      await openBoardTools(page);
      const stageControl = board.getByRole("button", {name: "Filter by stage: All"});
      const stageBox = await stageControl.boundingBox();
      expect(stageBox && stageBox.x >= 0 && stageBox.x + stageBox.width <= width + 1, `stage filter fits ${width}px`).toBe(true);
      await stageControl.click();
      const stagePicker = board.getByRole("dialog", {name: "Filter by stage"});
      await expect(stagePicker.getByRole("checkbox", {name: /Recon/})).toBeVisible();
      await expect(stagePicker.locator("label").filter({hasText: "Recon"})).toContainText("1");
      await expect(stagePicker.locator("label").filter({hasText: "No stage"})).toContainText("2");
      const pickerBox = await stagePicker.boundingBox();
      expect(pickerBox && pickerBox.x >= 0 && pickerBox.x + pickerBox.width <= width + 1, `stage picker fits ${width}px`).toBe(true);
      expect((await new AxeBuilder({page}).include("[aria-label='Filter by stage']").analyze()).violations).toEqual([]);
      await stagePicker.getByRole("checkbox", {name: /Recon/}).check();
      await page.keyboard.press("Escape");
      await expect(stagePicker).toHaveCount(0);
      await expect(board.getByRole("status").filter({hasText: "Showing stage Recon · 1 goal chat. Hold and Resume act only on these."})).toBeVisible({timeout: 60_000});
      await expect(proposal).toHaveCount(0);
      await expect(stagedCard).toBeVisible();
      await expect(board.getByRole("button", {name: "Hold active in Recon"})).toBeVisible();
      const filteredRead = await (await api.get("butler/board?stage=Recon")).json() as Board & {stages: Array<{label: string}>};
      expect(filteredRead.items.map(item => item.session_id)).toEqual([workId]);
      expect(filteredRead.stages.map(stage => stage.label)).toEqual(["Recon"]);
      await page.reload();
      await showBoard(page);
      await openBoardTools(page);
      await expect(board.getByRole("button", {name: "Filter by stage: Recon"})).toBeVisible({timeout: 60_000});
      await expect(stagedCard).toBeVisible({timeout: 60_000});
      await expect(proposal).toHaveCount(0);
      await board.getByRole("button", {name: "Clear stage filter"}).click();
      await expect(board.getByRole("button", {name: "Filter by stage: All"})).toBeVisible();
      await expect(proposal).toBeVisible({timeout: 60_000});
      await expect(board.getByRole("button", {name: "Hold all active"})).toBeVisible();
      // Unassign the item so the rest of the journey reads the card as before.
      const unassigned = await coreMutation(api, "patch", `engagements/${bounty}/work/${reconItemId}`, {assignee_session_id: null});
      expect(unassigned.ok(), await unassigned.text()).toBe(true);
      await expect(card).toBeVisible({timeout: 60_000});

      await showThreads(page);
      await expect(page.getByRole("combobox", {name: "Project for the new thread"})).toHaveValue(research);
      // Two threads: the first is still being answered when the second finishes.
      await startThread(page, PROMPTS.held);
      await expect.poll(stub.prompts, {timeout: 60_000}).toContain(PROMPTS.held);
      // The working thread shows the same Work block as a normal chat.
      await expect(page.getByRole("region", {name: "Butler's work"})).toBeVisible();
      await startThread(page, PROMPTS.quick);
      const conversation = page.getByRole("log", {name: "Butler thread messages"});
      await expect(conversation.getByText(ANSWERS.quick)).toBeVisible({timeout: 90_000});
      // Butler's Markdown tables read as tables: a bordered region as wide as the answer, start-aligned headers, unsplit words.
      const resultsTable = conversation.getByRole("region", {name: "Butler response table"});
      await expect(resultsTable.getByRole("columnheader")).toHaveText(["Item", "Status", "Last update"]);
      const measureTable = () => resultsTable.evaluate(region => {
        const table = region.querySelector("table")!;
        const header = table.querySelector("th")!;
        // The status text's own box: a cell is as tall as its row, so its height would count the Item column's lines.
        const status = table.querySelector("tbody tr:nth-child(2) td:nth-child(2)")!;
        const statusText = document.createRange();
        statusText.selectNodeContents(status);
        return {
          answerWidth: region.parentElement!.getBoundingClientRect().width,
          regionWidth: region.getBoundingClientRect().width,
          tableWidth: table.getBoundingClientRect().width,
          headerAlign: getComputedStyle(header).textAlign,
          border: getComputedStyle(region).borderTopStyle,
          statusText: status.textContent,
          statusLines: Math.ceil(statusText.getBoundingClientRect().height / parseFloat(getComputedStyle(status).lineHeight)),
        };
      });
      // The finished answer replaces the streamed one; a detached table has no computed style.
      let tableLayout = await measureTable();
      await expect.poll(async () => { tableLayout = await measureTable(); return tableLayout.headerAlign; }).toMatch(/^(start|left)$/);
      expect(tableLayout.border).toBe("solid");
      expect(tableLayout.regionWidth).toBeGreaterThanOrEqual(tableLayout.answerWidth - 1);
      expect(tableLayout.tableWidth).toBeGreaterThanOrEqual(tableLayout.regionWidth - 2);
      expect(tableLayout.statusText).toBe("in progress");
      expect(tableLayout.statusLines).toBe(1);
      // The saved answer replaces the streamed one, table included, at any moment.
      await expect(async () => { await resultsTable.screenshot({path: testInfo.outputPath("butler-mode-table.png"), timeout: 5_000}); }).toPass({timeout: 30_000});
      // The thread a question started is open, and the composer replies in it.
      await expect(page.getByRole("textbox", {name: "Message Butler"})).toHaveAttribute("placeholder", "Reply in this thread", {timeout: 30_000});
      await page.screenshot({path: testInfo.outputPath("butler-mode-threads.png")});
      // Threads are Core's: the open thread (in the URL) and its answer survive a reload.
      expect(new URL(page.url()).searchParams.get("thread")).toBeTruthy();
      await page.reload();
      await expect(page.getByRole("log", {name: "Butler thread messages"}).getByText(ANSWERS.quick)).toBeVisible({timeout: 60_000});
      // A thread reopened from its URL also replies in place: the follow-up stays in that thread.
      const quickThread = new URL(page.url()).searchParams.get("thread");
      await expect(page.getByRole("textbox", {name: "Message Butler"})).toHaveAttribute("placeholder", "Reply in this thread", {timeout: 30_000});
      const followUp = page.getByRole("textbox", {name: "Message Butler"});
      await followUp.fill("THREAD-B-FOLLOW-UP And last week?");
      await followUp.press("End");
      await page.getByRole("button", {name: "Send reply"}).click();
      await expect(page.getByRole("log", {name: "Butler thread messages"}).getByText("THREAD-B-FOLLOW-UP And last week?", {exact: true})).toBeVisible({timeout: 30_000});
      await expect.poll(stub.prompts, {timeout: 60_000}).toContain("THREAD-B-FOLLOW-UP And last week?");
      expect(new URL(page.url()).searchParams.get("thread")).toBe(quickThread);
      type ThreadList = {items: Array<{session_id: string; project: {id: string}}>};
      await expect.poll(async () => ((await (await api.get("butler/threads")).json()) as ThreadList).items.filter(item => item.project.id === research).length, {timeout: 30_000}).toBe(2);
      await showThreads(page);
      const rail = page.getByRole("navigation", {name: "Butler threads"});
      if (!await rail.isVisible()) await page.getByRole("button", {name: "Back to threads"}).click();
      await expect(rail.getByRole("button", {name: /THREAD-A.*Working/})).toBeVisible({timeout: 30_000});
      // On a wide screen the operator drags the dividers to size the threads
      // list and the open thread; the widths stay on this device across a reload,
      // and a double-click restores a divider's default.
      const railHandle = page.getByRole("separator", {name: "Resize threads list"});
      if (page.viewportSize()!.width <= 760) await expect(railHandle).toHaveCount(0);
      else {
        await expect(railHandle).toBeVisible();
        const threadPane = page.getByRole("region", {name: /^Thread: /});
        const drag = async (handle: typeof railHandle, by: number) => {
          const at = (await handle.boundingBox())!;
          await page.mouse.move(at.x + at.width / 2, at.y + at.height / 2);
          await page.mouse.down();
          await page.mouse.move(at.x + at.width / 2 + by / 2, at.y + at.height / 2, {steps: 4});
          await page.mouse.move(at.x + at.width / 2 + by, at.y + at.height / 2, {steps: 4});
          await page.mouse.up();
        };
        const railBefore = (await rail.boundingBox())!.width;
        const threadBefore = (await threadPane.boundingBox())!.width;
        await drag(railHandle, 40);
        await drag(page.getByRole("separator", {name: "Resize open thread"}), -60);
        const railAfter = (await rail.boundingBox())!.width;
        const threadAfter = (await threadPane.boundingBox())!.width;
        expect(Math.abs(railAfter - (railBefore + 40))).toBeLessThanOrEqual(2);
        expect(Math.abs(threadAfter - (threadBefore - 60))).toBeLessThanOrEqual(2);
        await page.reload();
        await expect(threadPane).toBeVisible({timeout: 60_000});
        expect(Math.abs((await rail.boundingBox())!.width - railAfter)).toBeLessThanOrEqual(2);
        expect(Math.abs((await threadPane.boundingBox())!.width - threadAfter)).toBeLessThanOrEqual(2);
        await page.screenshot({path: process.env.BUTLER_RESIZE_SHOT ?? testInfo.outputPath("butler-mode-resized.png")});
        await railHandle.dblclick();
        await expect.poll(async () => Math.round((await rail.boundingBox())!.width)).toBe(Math.round(railBefore));

        // Hiding both side columns leaves the thread alone at full width, on this device across a reload.
        await threadPane.getByRole("button", {name: "Hide threads list"}).click();
        await threadPane.getByRole("button", {name: "Hide board"}).click();
        await expect(rail).toHaveCount(0);
        await expect(page.getByRole("region", {name: "Status board"})).toHaveCount(0);
        await expect(page.getByRole("separator")).toHaveCount(0);
        const fullWidth = page.viewportSize()!.width;
        await expect.poll(async () => Math.round((await threadPane.boundingBox())!.width)).toBeGreaterThanOrEqual(fullWidth - 2);
        await page.reload();
        await expect(threadPane).toBeVisible({timeout: 60_000});
        await expect(rail).toHaveCount(0);
        await expect(threadPane.getByRole("button", {name: "Show board"})).toHaveAttribute("aria-pressed", "true");

        // Jump to latest appears once the thread is scrolled away from its newest message.
        const log = threadPane.getByRole("log", {name: "Butler thread messages"});
        const jump = threadPane.getByRole("button", {name: "Jump to latest message"});
        await expect(jump).toHaveCount(0);
        await log.evaluate(element => {
          const spacer = document.createElement("div");
          spacer.dataset.testSpacer = "true";
          spacer.style.minHeight = "3000px";
          element.prepend(spacer);
          element.scrollTop = 0;
          element.dispatchEvent(new Event("scroll"));
        });
        await expect(jump).toBeVisible();
        await jump.click();
        await expect(jump).toHaveCount(0);
        await expect.poll(() => log.evaluate(element => element.scrollHeight - element.scrollTop - element.clientHeight)).toBeLessThanOrEqual(2);
        await log.evaluate(element => element.querySelector("[data-test-spacer]")?.remove());

        // Choosing Oversight brings the board column back; the threads list returns from its toggle.
        const sections = page.getByRole("navigation", {name: "Butler sections"});
        await sections.getByRole("button", {name: /^Oversight/}).click();
        await expect(page.getByRole("region", {name: "Oversight"}).first()).toBeVisible();
        await sections.getByRole("button", {name: /^Board/}).click();
        await threadPane.getByRole("button", {name: "Show threads list"}).click();
        await expect(rail).toBeVisible();
        await expect(page.getByRole("region", {name: "Status board"})).toBeVisible();
      }
      expect(stub.prompts().filter(prompt => prompt.includes(PROMPTS.held))).toHaveLength(1);
      type Threads = {items: Array<{session_id: string; title: string; state: string; project: {id: string}}>};
      const threads = await (await api.get("butler/threads")).json() as Threads;
      expect(threads.items.map(item => item.title).sort()).toEqual([PROMPTS.held, PROMPTS.quick].sort());
      expect(threads.items.find(item => item.title === PROMPTS.held)?.state).toBe("working");
      // The panel's own Butler conversation is not replaced by a thread.
      const current = await (await api.get(`chat/control-assistant/session?engagement_id=${research}`)).json() as {id: string; metadata: Record<string, unknown>};
      expect(current.metadata.butler_thread).toBeUndefined();

      // A card opens the chat's brief; its transcript opens over Butler mode and closes with Esc.
      await showBoard(page);
      await card.getByRole("button", {name: new RegExp(`^${titlePattern}`)}).click();
      const brief = page.getByRole("region", {name: `Chat brief: ${workTitle}`});
      await expect(brief).toBeVisible({timeout: 60_000});
      expect(new URL(page.url()).searchParams.get("chat")).toBe(workId);
      await brief.getByRole("button", {name: "Open full chat"}).click();
      const popup = page.getByRole("dialog", {name: `Chat: ${workTitle}`});
      await expect(popup.getByRole("log")).toBeVisible();
      // The transcript loads (Core pages history only with replaced messages
      // included) and the popup sits inside the viewport, centred, even though
      // the transcript is taller than the viewport.
      await expect(popup.getByRole("log").getByText(PROMPTS.work)).toBeVisible({timeout: 30_000});
      await expect(popup.getByRole("alert")).toHaveCount(0);
      const box = await popup.boundingBox();
      const viewport = page.viewportSize();
      expect(box && viewport).toBeTruthy();
      expect(box!.x).toBeGreaterThanOrEqual(0);
      expect(box!.x + box!.width).toBeLessThanOrEqual(viewport!.width + 1);
      expect(box!.y).toBeGreaterThanOrEqual(0);
      expect(box!.y + box!.height).toBeLessThanOrEqual(viewport!.height + 1);
      await expect(popup.getByRole("button", {name: "Open in workbench"})).toBeInViewport();
      if (viewport!.width > 760) expect(Math.abs(box!.x + box!.width / 2 - viewport!.width / 2)).toBeLessThanOrEqual(2);
      await page.keyboard.press("Escape");
      await expect(popup).toHaveCount(0);
      await expect(brief).toBeVisible();
      await page.screenshot({path: testInfo.outputPath("butler-mode-brief.png")});

      // Ask Butler about a card: the thread runs in the card's project.
      await brief.getByRole("button", {name: "Ask Butler about this"}).click();
      // On a phone the goal waits in the question bar until the operator opens the composer.
      const question = page.getByRole("region", {name: "Your question to Butler"});
      await expect(question.or(page.getByRole("textbox", {name: "Message Butler"})).first()).toBeVisible();
      if (await question.isVisible()) await question.getByRole("button", {name: "Ask Butler", exact: true}).click();
      await expect(page.getByRole("combobox", {name: "Project for the new thread"})).toHaveValue(bounty);
      await page.screenshot({path: testInfo.outputPath("butler-mode-ask-about.png")});
      const composer = page.getByRole("textbox", {name: "Message Butler"});
      await composer.fill(PROMPTS.about);
      await page.getByRole("button", {name: "Start thread"}).click();
      await expect(page.getByRole("log", {name: "Butler thread messages"}).getByText(ANSWERS.about)).toBeVisible({timeout: 90_000});
      expect(stub.prompts().find(prompt => prompt.endsWith(PROMPTS.about))).toContain(`About the chat "${workTitle}" (conversation ${workId} in this project)`);
      const aboutThread = (await (await api.get("butler/threads")).json() as Threads).items.find(item => item.title === PROMPTS.about);
      expect(aboutThread?.project.id).toBe(bounty);
      // Asking about the same chat again quotes it into the open thread (same project).
      // Asking about a goal in the open thread's project quotes into that thread.
      await showBoard(page);
      if (!await brief.isVisible()) await card.getByRole("button", {name: new RegExp(`^${titlePattern}`)}).click();
      await brief.getByRole("button", {name: "Ask Butler about this"}).click();
      await expect(question.or(page.getByRole("textbox", {name: "Message Butler"})).first()).toBeVisible();
      if (await question.isVisible()) await question.getByRole("button", {name: "Ask Butler", exact: true}).click();
      await expect(composer).toHaveAttribute("placeholder", "Reply in this thread", {timeout: 30_000});
      await composer.fill("QUOTE-FOLLOW-UP Is it still running?");
      await page.getByRole("button", {name: "Send reply"}).click();
      await expect.poll(() => stub.prompts().find(prompt => prompt.endsWith("QUOTE-FOLLOW-UP Is it still running?")) ?? "", {timeout: 60_000})
        .toContain(`About the chat "${workTitle}" (conversation ${workId} in this project)`);
      expect(((await (await api.get("butler/threads")).json()) as Threads).items.filter(item => item.project.id === bounty).map(item => item.session_id)).toEqual([aboutThread!.session_id]);

      // Stop from the brief; the board shows the change only after Core reports it:
      // the goal pauses and its card moves from Active to Idle.
      await showBoard(page);
      if (!await brief.isVisible()) await card.getByRole("button", {name: new RegExp(`^${titlePattern}`)}).click();
      await brief.getByRole("button", {name: "Stop"}).click();
      await page.getByRole("dialog").getByRole("button", {name: "Stop response"}).click();
      await brief.getByRole("button", {name: "Back to board"}).click();
      await expect(card).toHaveCount(0, {timeout: 90_000});
      const pausedCard = bountyGroup.getByRole("article", {name: `${workTitle}: Paused, Idle`});
      await expect(pausedCard).toBeVisible({timeout: 30_000});
      await expect(pausedCard).toContainText("Paused");
      await expect(sectionHead("idle")).toContainText("Idle2");
      await expect(sectionHead("active")).toHaveCount(0);
      await expect.poll(async () => ((await (await api.get(`chat/session-activity?engagement_id=${bounty}`)).json()) as Activity)
        .find(item => item.session_id === workId)?.state, {timeout: 60_000}).toBe("idle");
      expect((await (await api.get(`chat/sessions/${workId}/goal`)).json() as {status: string}).status).toBe("paused");

      // Resume idle goals: a ticked paused card
      // resumes through Core, then Resume all idle reads Core's list and confirms.
      const goalStatus = async () => (await (await api.get(`chat/sessions/${workId}/goal`)).json() as {status: string}).status;
      // A running goal bumps its revision each turn; re-read until the pause lands.
      const pauseIfRunning = () => expect(async () => {
        if (await goalStatus() !== "running") return;
        const goal = await (await api.get(`chat/sessions/${workId}/goal`)).json() as {revision: number};
        const written = await coreMutation(api, "post", `chat/sessions/${workId}/goal/actions`, {expected_revision: goal.revision, action: "pause"});
        expect(written.ok() || written.status() === 409, await written.text()).toBe(true);
        expect(await goalStatus()).not.toBe("running");
      }).toPass({timeout: 60_000});
      const selection = board.getByRole("region", {name: "Selected goal chats"});
      // A proposed goal can be ticked, but never offers Resume.
      await proposal.getByRole("checkbox").check();
      await expect(selection).toContainText("1 selected");
      await expect(selection.getByRole("button", {name: /^Resume/})).toHaveCount(0);
      await selection.getByRole("button", {name: "Clear", exact: true}).click();
      await expect(selection).toHaveCount(0);
      await pausedCard.getByRole("checkbox", {name: `Select ${workTitle}`}).check();
      await expect(selection).toContainText("1 selected");
      await expect(sectionHead("idle")).toContainText("1 selected");
      await selection.getByRole("button", {name: "Resume 1"}).click();
      await expect(board.getByRole("status").filter({hasText: "Resumed 1 goal."})).toBeVisible({timeout: 60_000});
      await expect(selection).toHaveCount(0);
      await expect.poll(goalStatus, {timeout: 60_000}).not.toBe("paused");
      await expect(pausedCard).toHaveCount(0, {timeout: 60_000});
      await expect.poll(async () => ((await (await api.get(`chat/session-activity?engagement_id=${bounty}`)).json()) as Activity)
        .find(item => item.session_id === workId)?.state, {timeout: 90_000}).toBe("idle");
      await pauseIfRunning();
      await expect(pausedCard).toBeVisible({timeout: 30_000});
      await openBoardTools(page);
      await board.getByRole("button", {name: "Resume all idle"}).click();
      const resumeDialog = page.getByRole("dialog");
      await expect(resumeDialog).toContainText("Resume 1 idle goal?");
      await expect(resumeDialog).toContainText("Proposed goals are not started.");
      await resumeDialog.getByRole("button", {name: "Resume 1"}).click();
      await expect(board.getByRole("status").filter({hasText: "Resumed 1 goal."})).toBeVisible({timeout: 60_000});
      await expect.poll(goalStatus, {timeout: 60_000}).not.toBe("paused");
      await expect(proposal).toBeVisible();
      expect((await (await api.get(`chat/sessions/${proposalId}/goal`)).json() as {status: string}).status).toBe("draft");
      // Leave the chat quiet again for the rest of the journey.
      await expect.poll(async () => ((await (await api.get(`chat/session-activity?engagement_id=${bounty}`)).json()) as Activity)
        .find(item => item.session_id === workId)?.state, {timeout: 90_000}).toBe("idle");
      await pauseIfRunning();

      // Butler's own places: Oversight and Settings tabs, and the project's ongoing thread.
      const sections = page.getByRole("navigation", {name: "Butler sections"});
      if (await sections.isVisible()) {
        await sections.getByRole("button", {name: "Oversight"}).click();
        await expect(page.getByRole("region", {name: "Oversight", exact: true})).toBeVisible();
        await sections.getByRole("button", {name: "Settings"}).click();
        await expect(page.getByRole("region", {name: "Butler configuration"}).getByRole("region", {name: "Butler settings"})).toBeVisible({timeout: 60_000});
        await sections.getByRole("button", {name: "Board"}).click();
      }
      await showThreads(page);
      if (!await rail.isVisible()) await page.getByRole("button", {name: "Back to threads"}).click();
      // One searchable picker, not a row per project: Core may hold a thousand projects.
      await rail.getByRole("button", {name: /^Project thread:/}).click();
      await rail.getByRole("combobox", {name: "Search projects"}).fill("research");
      await expect(rail.getByRole("option", {name: /Research fixture/})).toBeVisible();
      await expect(rail.getByRole("option", {name: /Bounty fixture/})).toHaveCount(0);
      await rail.getByRole("combobox", {name: "Search projects"}).press("Enter");
      await expect(page.getByRole("region", {name: "Butler in Research fixture"}).getByRole("textbox", {name: "Ask Butler a question"})).toBeVisible({timeout: 60_000});
      if (await page.getByRole("button", {name: "Back to threads"}).isVisible()) await page.getByRole("button", {name: "Back to threads"}).click();

      // After a reload the held thread's card comes from Core, not this tab's stream.
      await showThreads(page);
      if (!await rail.isVisible()) await page.getByRole("button", {name: "Back to threads"}).click();
      await rail.getByRole("button", {name: /THREAD-A/}).click();
      await expect(page.getByRole("region", {name: "Butler's work"})).toBeVisible({timeout: 30_000});
      await expect(page.getByText("Butler is working on this thread…")).toHaveCount(0);
      // Replying to a working thread: the send button is Stop, like a normal chat.
      const composerForm = page.locator("form").filter({has: page.getByRole("textbox", {name: "Message Butler"})});
      await expect(composerForm.getByRole("button", {name: "Stop response"})).toBeVisible();
      await expect(composerForm.getByRole("button", {name: "Send reply"})).toHaveCount(0);
      // The held thread finishes on its own and shows Butler's answer.
      releaseThread();
      await showThreads(page);
      if (!await rail.isVisible()) await page.getByRole("button", {name: "Back to threads"}).click();
      await rail.getByRole("button", {name: /THREAD-A/}).click();
      await expect(page.getByRole("log", {name: "Butler thread messages"}).getByText(ANSWERS.held)).toBeVisible({timeout: 90_000});

      // Archive the answered thread: it leaves Butler mode and stays an archived chat.
      const heldId = threads.items.find(item => item.title === PROMPTS.held)!.session_id;
      await page.getByRole("button", {name: "Archive", exact: true}).click();
      await expect(page.getByRole("button", {name: "Archive", exact: true})).toHaveCount(0);
      await expect.poll(() => new URL(page.url()).searchParams.get("thread")).toBeNull();
      await expect.poll(async () => ((await (await api.get("butler/threads")).json()) as Threads).items.some(item => item.session_id === heldId)).toBe(false);
      expect(((await (await api.get(`chat-sessions/${heldId}`)).json()) as {metadata: {archived_at?: string}}).metadata.archived_at).toBeTruthy();
      // Delete asks first; Cancel keeps the thread, Delete thread removes it from Core.
      const quickId = threads.items.find(item => item.title === PROMPTS.quick)!.session_id;
      await showThreads(page);
      if (!await rail.isVisible()) await page.getByRole("button", {name: "Back to threads"}).click();
      await rail.getByRole("button", {name: /THREAD-B/}).click();
      await page.getByRole("button", {name: "Delete", exact: true}).click();
      const confirm = page.getByRole("group", {name: "Confirm delete"});
      await expect(confirm).toBeVisible();
      await expect(confirm).toBeInViewport();
      await confirm.getByRole("button", {name: "Cancel"}).click();
      await expect(confirm).toHaveCount(0);
      await page.getByRole("button", {name: "Delete", exact: true}).click();
      await confirm.getByRole("button", {name: "Delete thread"}).click();
      await expect.poll(async () => (await api.get(`chat-sessions/${quickId}`)).status()).toBe(404);
      expect(((await (await api.get("butler/threads")).json()) as Threads).items.some(item => item.session_id === quickId)).toBe(false);

      // Ticked threads archive or delete together from the threads list; Delete asks first.
      await startThread(page, "THREAD-C Anything blocked?");
      await expect.poll(async () => ((await (await api.get("butler/threads")).json()) as Threads).items.find(item => item.title === "THREAD-C Anything blocked?" && item.state !== "working")?.session_id, {timeout: 60_000}).toBeTruthy();
      const newThreadId = ((await (await api.get("butler/threads")).json()) as Threads).items.find(item => item.title === "THREAD-C Anything blocked?")!.session_id;
      await expect.poll(() => new URL(page.url()).searchParams.get("thread"), {timeout: 60_000}).toBe(newThreadId);
      await showThreads(page);
      const backToThreads = page.getByRole("button", {name: "Back to threads"});
      // Only a phone shows the list in place of the open thread.
      if (await backToThreads.isVisible()) {
        await backToThreads.click();
        await expect.poll(() => new URL(page.url()).searchParams.get("thread")).toBeNull();
      }
      await expect(rail).toBeVisible();
      const remaining = ((await (await api.get("butler/threads")).json()) as Threads).items.filter(item => item.state !== "working");
      for (const item of remaining) await expect(rail.getByRole("checkbox", {name: `Select ${item.title}`})).toBeEnabled({timeout: 60_000});
      const selectAllThreads = rail.getByRole("checkbox", {name: "Select all available threads"});
      await selectAllThreads.check();
      const bulk = rail.getByRole("group", {name: "Selected threads"});
      await expect(bulk.getByText(`${remaining.length} selected`)).toBeVisible();
      for (const item of remaining) await expect(rail.getByRole("checkbox", {name: `Select ${item.title}`})).toBeChecked();
      await selectAllThreads.uncheck();
      await expect(bulk).toHaveCount(0);
      await selectAllThreads.check();
      await bulk.getByRole("button", {name: "Delete", exact: true}).click();
      const bulkConfirm = bulk.getByRole("group", {name: "Confirm delete"});
      await expect(bulkConfirm.getByText(`Delete ${remaining.length} threads and their messages?`)).toBeVisible();
      await bulkConfirm.getByRole("button", {name: "Cancel"}).click();
      await expect(bulkConfirm).toHaveCount(0);
      await bulk.getByRole("button", {name: "Archive", exact: true}).click();
      await expect(rail.getByRole("status")).toHaveText(`Archived ${remaining.length} threads.`);
      await expect(bulk).toHaveCount(0);
      for (const item of remaining) {
        expect(((await (await api.get(`chat-sessions/${item.session_id}`)).json()) as {metadata: {archived_at?: string}}).metadata.archived_at).toBeTruthy();
      }
      expect(((await (await api.get("butler/threads")).json()) as Threads).items.some(item => remaining.some(selected => selected.session_id === item.session_id))).toBe(false);

      expect((await new AxeBuilder({page}).analyze()).violations).toEqual([]);
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1)).toBe(true);
      for (const control of await page.getByRole("button").all()) {
        if (!await control.isVisible()) continue;
        const box = await control.boundingBox();
        const name = await control.getAttribute("aria-label") ?? await control.textContent();
        if (box && (await control.getAttribute("aria-label"))) expect(Math.min(box.width, box.height), `icon control ${name}`).toBeGreaterThanOrEqual(28);
      }
      // All projects opens the Projects page: in the top bar, or under More on a phone.
      const allProjects = page.getByRole("link", {name: "All projects"});
      if (!await allProjects.isVisible()) await page.getByRole("tab", {name: /More/}).click();
      await expect(allProjects).toBeInViewport();
      await allProjects.click();
      await expect(page).toHaveURL(`${core.origin}/projects`);
      await expect(page.getByRole("heading", {name: "Projects", exact: true})).toBeVisible({timeout: 30_000});
      await page.goBack();
      await expect(page.getByRole("heading", {name: "Butler", exact: true})).toBeVisible();
      await testInfo.attach("butler-mode-lan", {body: JSON.stringify({origin: core.origin, build: "production", project: testInfo.project.name,
        viewport: page.viewportSize(), asset: entry, assetSha256: build.assets[entry!],
        result: "The Butler launcher opened Butler mode; the board, grouped by project, listed only goal chats in Active, Idle and a collapsed Completed with per-section counts and distinct dots, and Completed stayed open across a reload once opened; a card opened its brief and its transcript pop-up closed with Esc; Oversight, Settings and the project thread opened in place; the board listed another project's running chat and its search beside Group filtered it as typed; Stage beside Group listed Recon and No stage with counts, narrowed the board through Core to the Recon chat with Hold and Resume scoped to it, kept the filter across a reload, and Clear stage filter restored every chat; the project picker found a project by typing and opened it with Enter; two Butler threads ran at once and the second answered while the first worked; its answer's Markdown table showed in a bordered, answer-wide region with start-aligned headers and one-line status cells; the open thread survived a reload; Ask Butler about this started a thread in the card's project with the chat named, and asking again quoted the chat into that open thread; Stop ended the chat's response, which paused its goal, and the board moved the card from Active to Idle after Core reported it; the proposed goal had no checkbox, a ticked paused card resumed through Resume 1, and Resume all idle confirmed and resumed it again while leaving the proposal a draft; the working thread showed the chat Activity card, live and again from Core after a reload, with Stop in place of Send; the held thread then showed its answer; Archive removed it from Butler mode and Core kept it as an archived chat; Delete asked first, Cancel kept the thread, and Delete thread removed it from Core; All projects opened the Projects page and Back returned to Butler mode."}), contentType: "application/json"});
    } finally {
      await api.dispose();
    }
  }, [
    {name: "release held Butler thread", dispose: async () => { releaseThread(); }},
    {name: "release held chat", dispose: async () => { releaseWork(); await running; }},
    {name: "model stub", dispose: () => stopModelStub(stub)},
    {name: "Butler mode fixture Core", dispose: async () => { if (core) await stopCore(core); }},
  ]);
});

test("assistant upgrade Butler mode settings save while Butler works and match full Assistant settings on production LAN Core", async ({page}, testInfo) => {
  test.setTimeout(120_000);
  let releaseAnswer!: () => void;
  const stub = await startModelStub(new Promise<void>(resolve => { releaseAnswer = resolve; }), Promise.resolve());
  const core = await startCore();
  const api = await playwrightRequest.newContext({baseURL: `${core.origin}/api/v1/`, extraHTTPHeaders: {Authorization: `Bearer ${core.token}`}});
  await withOwnedCleanup(async () => {
    await waitForCoreApi(api, 90_000);
    const create = async (route: string, data: object) => {
      const result = await coreMutation(api, "post", route, data);
      expect(result.ok(), await result.text()).toBe(true);
      return await result.json() as {id: string; revision: number};
    };
    const project = await create("engagements", {name: "Butler page settings fixture", status: "active", metadata: {}});
    const harness = async (name: string, model: string) => create("harnesses", {
      name, kind: "codex_app_server", executable: "/bin/true", default_model: model, enabled: true,
      privacy: {local_only: true, permits_sensitive_data: true},
      capabilities: {models: [model], model_options: [{model, default_reasoning_effort: "low",
        reasoning_efforts: [{id: "low", label: "Low"}, {id: "high", label: "High"}, {id: "max", label: "Max"}]}]},
    });
    const first = await harness("First harness", "first-model");
    const second = await harness("Second harness", "second-model");
    const provider = await create("providers", {name: "Settings fixture model", provider_type: "vllm", endpoint: `${stub.origin}/v1`,
      enabled: true, is_local: true, model_allowlist: ["security-model"],
      privacy: {local_only: true, residency: [], permits_sensitive_data: false}, metadata: {default_model: "security-model", options: {context_window: 131072}}});
    const session = await create("chat/control-assistant/session", {engagement_id: project.id, backend: "harness",
      harness_profile_id: first.id, model: "first-model", harness_reasoning_effort: "low"});
    type Saved = {revision: number; settings: {profile_id: string; model: string; harness_reasoning_effort: string | null}};
    const saved = async () => await (await api.get(`chat-sessions/${session.id}/assistant-config`)).json() as Saved;
    // A Butler turn, name or summary saves the chat too, and each save moves its revision.
    const moveRevision = async (title: string) => {
      const before = (await saved()).revision;
      const moved = await coreMutation(api, "patch", `chat-sessions/${session.id}`, {title, expected_revision: before});
      expect(moved.ok(), await moved.text()).toBe(true);
      expect((await saved()).revision).toBeGreaterThan(before);
    };
    await pairBrowser(page, core, "Butler page settings browser");
    // Opening the project selects it, as an operator does; Settings then shows its Butler.
    await page.goto(`${core.origin}/projects/${encodeURIComponent(project.id)}/workbench`);
    await expect.poll(() => page.evaluate(id => Object.values(localStorage).some(value => value.includes(id)), project.id)).toBe(true);
    await page.goto(`${core.origin}/butler?section=settings`);
    const settings = page.getByRole("region", {name: "Butler settings", exact: true});
    const effort = settings.getByRole("combobox", {name: "Butler effort"});
    const save = settings.getByRole("button", {name: "Save"});
    await expect(effort).toHaveValue("low", {timeout: 20_000});

    await moveRevision("Butler answered a check");
    await effort.selectOption("max");
    await save.click();
    await expect(settings.getByText(/^Saved\./)).toBeVisible();
    expect((await saved()).settings.harness_reasoning_effort).toBe("max");

    await moveRevision("Butler answered another check");
    await settings.getByRole("combobox", {name: "Butler model"}).selectOption({label: "Second harness · second-model"});
    await effort.selectOption("high");
    await save.click();
    await expect(settings.getByText(/^Saved\./)).toBeVisible();
    expect((await saved()).settings).toMatchObject({profile_id: second.id, model: "second-model", harness_reasoning_effort: "high"});

    const voice = settings.getByRole("combobox", {name: "Pause Voice after"});
    await voice.selectOption("30");
    await expect(settings.getByText("Saved for the next Voice session on this Core.")).toBeVisible();

    await page.reload();
    await expect(effort).toHaveValue("high", {timeout: 20_000});
    await expect(settings.getByRole("combobox", {name: "Butler model"}).locator("option:checked")).toHaveText("Second harness · second-model");
    await expect(voice).toHaveValue("30");
    expect((await new AxeBuilder({page}).include('[aria-label="Butler settings"]').analyze()).violations).toEqual([]);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1)).toBe(true);

    // Another project's Butler and back: the picker keeps the form open.
    const picker = page.getByRole("region", {name: "Butler settings for this project"}).getByRole("combobox", {name: "Project"});
    await picker.selectOption({label: "Scratch Project"});
    await expect(settings).toBeVisible();
    await picker.selectOption({label: "Butler page settings fixture"});
    await expect(effort).toHaveValue("high");

    // A provider model nobody verified yet: Save checks its tools, then switches.
    const model = settings.getByRole("combobox", {name: "Butler model"});
    await model.selectOption({label: "Settings fixture model · security-model"});
    await save.click();
    await expect(settings.getByText(/^Saved\./)).toBeVisible({timeout: 20_000});
    expect((await saved()).settings).toMatchObject({profile_id: provider.id, model: "security-model"});

    // While Butler answers, a new model waits for that answer and the form keeps showing the choice.
    const answering = coreMutation(api, "post", "chat/completions", {engagement_id: project.id, backend: "provider", provider_id: provider.id,
      model: "security-model", control_assistant: true, session_id: session.id, stream: false, tools_enabled: false, include_knowledge: false,
      messages: [{role: "user", content: PROMPTS.held}]});
    await expect.poll(() => stub.prompts().some(prompt => prompt.includes(PROMPTS.held)), {timeout: 20_000}).toBe(true);
    await model.selectOption({label: "Second harness · second-model"});
    await effort.selectOption("max");
    await save.click();
    const waiting = settings.getByText("Saved. second-model starts after Butler’s current work; security-model answers until then.");
    await expect(waiting).toBeVisible();
    await expect(model.locator("option:checked")).toHaveText("Second harness · second-model");
    await expect(effort).toHaveValue("max");
    expect((await saved()).settings.model).toBe("security-model");
    await page.screenshot({path: testInfo.outputPath("butler-settings-waiting.png")});
    releaseAnswer();
    expect((await answering).ok()).toBe(true);
    await expect(waiting).toHaveCount(0, {timeout: 20_000});
    await expect(effort).toHaveValue("max");
    expect((await saved()).settings).toMatchObject({profile_id: second.id, model: "second-model", harness_reasoning_effort: "max"});

    await settings.getByRole("button", {name: "Full Assistant settings"}).click();
    const full = page.getByRole("dialog", {name: "Assistant settings"});
    await expect(full).toContainText("second-model", {timeout: 30_000});
    await testInfo.attach("butler-page-settings-lan", {body: JSON.stringify({origin: core.origin, project: testInfo.project.name,
      viewport: page.viewportSize(), saved: await saved()}), contentType: "application/json"});
  }, [
    {name: "held answer", dispose: async () => releaseAnswer()},
    {name: "API context", dispose: () => api.dispose()},
    {name: "Core fixture", dispose: () => stopCore(core)},
    {name: "model stub", dispose: () => stopModelStub(stub)},
  ]);
});

test("Butler reply typography keeps long updates readable on production LAN Core", async ({page}, testInfo) => {
  test.setTimeout(150_000);
  const longHeading = "Review the examples across the help center, including follow-up changes from each project";
  const identifier = "release_notes_".repeat(18) + "fixture";
  const code = "example=" + "x".repeat(180);
  const answer = [
    "## Review summary",
    "The first pass is ready. Read the [review notes](/projects) before publishing.",
    `### ${longHeading}`,
    `**Pending.** Recheck the identifier \`${identifier}\` and record the outcome.`,
    `\`\`\`text\n${code}\n\`\`\``,
    RESULTS_TABLE,
  ].join("\n\n");
  const prompt = "Summarize the readability fixture.";
  const stub = await startModelStub(Promise.resolve(), Promise.resolve(), () => Promise.resolve(answer));
  let core: TestCore | undefined;
  await withOwnedCleanup(async () => {
    core = await startCore();
    const api = await playwrightRequest.newContext({baseURL: `${core.origin}/api/v1/`, extraHTTPHeaders: {Authorization: `Bearer ${core.token}`}});
    try {
      await waitForCoreApi(api, 60_000);
      const create = async <T,>(route: string, data: object): Promise<T> => {
        const response = await coreMutation(api, "post", route, data);
        expect(response.ok(), await response.text()).toBe(true);
        return await response.json() as T;
      };
      const project = await create<{id: string}>("engagements", {name: "Reply typography fixture", status: "active", metadata: {}});
      const provider = await create<{id: string; revision: number}>("providers", {name: "Reply typography model", provider_type: "vllm",
        endpoint: `${stub.origin}/v1`, enabled: true, is_local: true, model_allowlist: ["security-model"],
        privacy: {local_only: true, residency: [], permits_sensitive_data: false},
        metadata: {default_model: "security-model", options: {context_window: 32768}}});
      await create(`providers/${provider.id}/capabilities/verify`, {model: "security-model", expected_revision: provider.revision});
      const runtime = {backend: "provider", provider_id: provider.id, model: "security-model", engagement_id: project.id};
      await create("chat/control-assistant/session", runtime);
      const title = "Release review";
      const thread = await create<{id: string}>("chat/control-assistant/session", {...runtime, title, thread: true});
      await create("chat/completions", {...runtime, control_assistant: true, session_id: thread.id, stream: false,
        tools_enabled: false, include_knowledge: false, messages: [{role: "user", content: prompt}]});

      const build = await (await page.request.get(`${core.origin}/web-build.json`)).json() as {assets: Record<string, string>};
      const entry = Object.keys(build.assets).find(asset => /^assets\/index-.+\.js$/.test(asset))!;
      expect(entry).toBeTruthy();
      expect(createHash("sha256").update(await (await page.request.get(`${core.origin}/${entry}`)).body()).digest("hex")).toBe(build.assets[entry]);

      await page.addInitScript(id => localStorage.setItem("nebula.engagement", id), project.id);
      await pairBrowser(page, core, "Butler reply typography LAN browser");
      await page.goto(`${core.origin}/butler?tab=threads&project=${project.id}`);
      // Butler names a thread after its first answer, so find it by its project.
      await page.getByRole("navigation", {name: "Butler threads"}).getByRole("button", {name: /Reply typography fixture$/}).click();
      const log = page.getByRole("log", {name: "Butler thread messages"});
      const mainHeading = log.getByRole("heading", {name: "Review summary", level: 2});
      const sectionHeading = log.getByRole("heading", {name: longHeading, level: 3});
      await expect(sectionHeading).toBeVisible();
      const fontSize = (element: HTMLElement) => parseFloat(getComputedStyle(element).fontSize);
      expect(await mainHeading.evaluate(fontSize)).toBeGreaterThan(await sectionHeading.evaluate(fontSize));
      const link = log.getByRole("link", {name: "review notes"});
      await expect(link).toHaveAttribute("href", "/projects");
      await expect(link).toHaveCSS("text-decoration-line", "underline");

      const inlineCode = log.locator("p code").filter({hasText: identifier});
      expect(await inlineCode.textContent()).toBe(identifier);
      const inlineLines = await inlineCode.evaluate(node => node.getClientRects().length);
      expect(inlineLines).toBeGreaterThan(1);
      const block = log.locator("pre");
      await expect(block).toHaveText(code);
      await block.focus();
      await expect(block).toBeFocused();
      expect(await block.evaluate(node => node.scrollWidth > node.clientWidth)).toBe(true);
      const table = log.getByRole("region", {name: "Butler response table"});
      await expect(table.getByRole("table")).toBeVisible();
      await expect(table).toHaveAttribute("tabindex", "0");
      // This fixture's three columns need horizontal scrolling at 320 px.
      if (page.viewportSize()!.width === 320) {
        expect(await table.evaluate(node => node.scrollWidth > node.clientWidth)).toBe(true);
      }
      expect(await log.evaluate(node => node.scrollWidth - node.clientWidth)).toBeLessThanOrEqual(1);
      expect((await new AxeBuilder({page}).include('[role="log"][aria-label="Butler thread messages"]').withTags(["wcag2a", "wcag2aa"]).analyze()).violations).toEqual([]);

      await page.reload();
      await expect(sectionHeading).toBeVisible();
      await expect(inlineCode).toHaveText(identifier);
      await testInfo.attach("butler-reply-lan", {body: JSON.stringify({origin: core.origin, bundle: entry, viewport: page.viewportSize()}), contentType: "application/json"});
    } finally {
      await api.dispose();
    }
  }, [
    {name: "Butler reply fixture Core", dispose: () => core ? stopCore(core) : Promise.resolve()},
    {name: "Butler reply fixture model", dispose: () => stopModelStub(stub)},
  ]);
});

test("Butler goal brief preserves the original objective on production LAN Core", async ({page, isMobile}, testInfo) => {
  test.setTimeout(150_000);
  const stub = await startModelStub(Promise.resolve(), Promise.resolve());
  let core: TestCore | undefined;
  await withOwnedCleanup(async () => {
    core = await startCore();
    const api = await playwrightRequest.newContext({baseURL: `${core.origin}/api/v1/`, extraHTTPHeaders: {Authorization: `Bearer ${core.token}`}});
    try {
      await waitForCoreApi(api, 60_000);
      const create = async <T,>(route: string, data: object): Promise<T> => {
        const response = await coreMutation(api, "post", route, data);
        expect(response.ok(), await response.text()).toBe(true);
        return await response.json() as T;
      };
      const project = await create<{id: string}>("engagements", {name: "Goal brief fixture", status: "active", metadata: {}});
      const provider = await create<{id: string; revision: number}>("providers", {name: "Goal brief fixture model", provider_type: "vllm",
        endpoint: `${stub.origin}/v1`, enabled: true, is_local: true, model_allowlist: ["security-model"],
        privacy: {local_only: true, residency: [], permits_sensitive_data: false},
        metadata: {default_model: "security-model", options: {context_window: 32768}}});
      await create(`providers/${provider.id}/capabilities/verify`, {model: "security-model", expected_revision: provider.revision});
      const runtime = {backend: "provider", provider_id: provider.id, model: "security-model"};
      const title = "Review the help center draft";
      const sourcePath = "docs/help-center/drafts/account-setup/2026-12/accessibility-and-recovery/revision-notes-for-reviewers.md";
      const objective = [
        "Review the help center draft for clarity and completeness.",
        "Start with the account setup guide and check that the steps match the current screen.",
        "Pay particular attention to first-time sign-in, account recovery, and the settings that require confirmation.",
        "Preserve the original examples where they still work and flag each example that needs new screenshots.",
        `Use ${sourcePath} as the reference for the review.`,
        "Record open questions in the shared notes so the next reviewer can follow up.",
        "Send a concise summary once all the sections have been checked.",
      ].join(" ");
      const structured = [
        "# Review scope",
        "Review the help center draft for clarity and completeness. Begin with account setup, then check recovery and notification settings.",
        "## Review steps",
        `1. Check the headings in \`${sourcePath}\`.\n2. Verify the examples on desktop and mobile.\n3. Record feedback in the shared notes.`,
        "## Handoff",
        "- Flag examples that need new screenshots.\n- Include the review ID `FR-2026-12-11-ACCOUNTS` in the summary.",
      ].join("\n\n");
      const completion_criteria = ["Every heading has been checked", "Review feedback is recorded"];
      const {session} = await create<{session: {id: string}}>("chat/goal-conversations", {...runtime,
        engagement_id: project.id, title, objective, completion_criteria, proposed_by_butler: true});
      const route = `chat/sessions/${session.id}/goal`;

      const build = await (await page.request.get(`${core.origin}/web-build.json`)).json() as {assets: Record<string, string>};
      const entry = Object.keys(build.assets).find(asset => /^assets\/index-.+\.js$/.test(asset))!;
      expect(entry).toBeTruthy();
      expect(createHash("sha256").update(await (await page.request.get(`${core.origin}/${entry}`)).body()).digest("hex")).toBe(build.assets[entry]);

      await page.addInitScript(id => localStorage.setItem("nebula.engagement", id), project.id);
      await pairBrowser(page, core, "Goal brief LAN browser");
      await page.goto(`${core.origin}/butler?project=${project.id}`);
      await showBoard(page);
      const board = page.getByRole("region", {name: "Status board"});
      await board.getByRole("button", {name: new RegExp(`^${title}`)}).click();
      const overview = page.getByRole("region", {name: "Goal overview"});
      const summary = overview.getByText("Full goal instructions", {exact: true});
      const instructions = summary.locator("..");
      const paragraphs = instructions.locator("p");
      const original = instructions.getByText("Original text", {exact: true});
      const raw = original.locator("..").locator("pre");
      const copy = instructions.getByRole("button", {name: "Copy original goal instructions"});
      const capture = async (name: string) => {
        await summary.evaluate(element => element.scrollIntoView({block: "start"}));
        const screenshot = testInfo.outputPath(`${name}.png`);
        await page.screenshot({path: screenshot});
        await testInfo.attach(name, {path: screenshot, contentType: "image/png"});
      };
      await expect(overview.getByText("Objective preview")).toBeVisible();
      await expect(paragraphs.first()).toBeHidden();
      await expect(overview.getByRole("list", {name: "Work in order"})).toHaveCount(0);
      await expect(overview.getByText(completion_criteria[0], {exact: true})).toBeVisible();
      await expect(overview.getByText(completion_criteria[1], {exact: true})).toBeVisible();
      if (isMobile) await summary.tap();
      else await summary.press("Enter");
      await expect(paragraphs).toHaveCount(3);
      await expect(paragraphs.first()).toBeVisible();
      await expect(overview.getByText("Objective preview")).toBeHidden();
      if (!isMobile) await expect(summary).toBeFocused();
      expect((await paragraphs.allTextContents()).join("")).toBe(objective);
      const first = (await paragraphs.nth(0).boundingBox())!;
      const second = (await paragraphs.nth(1).boundingBox())!;
      expect(second.y - (first.y + first.height)).toBeGreaterThanOrEqual(8);
      await expect(raw).toBeHidden();
      expect((await summary.boundingBox())?.height).toBeGreaterThanOrEqual(44);
      expect((await copy.boundingBox())?.width).toBeGreaterThanOrEqual(44);
      expect((await copy.boundingBox())?.height).toBeGreaterThanOrEqual(44);
      expect(await overview.evaluate(node => node.scrollWidth <= node.clientWidth + 1)).toBe(true);
      await capture("legacy-instructions");

      // LAN HTTP uses the copy event fallback. Record its actual clipboard payload.
      await page.evaluate(() => window.addEventListener("copy", event => {
        document.body.dataset.copiedGoal = event.clipboardData?.getData("text/plain");
      }));
      await copy.click();
      await expect(instructions.getByRole("status")).toHaveText("Original text copied.");
      await expect(page.locator("body")).toHaveAttribute("data-copied-goal", objective);
      await original.click();
      await expect(raw).toBeVisible();
      expect(await raw.textContent()).toBe(objective);
      await original.click();

      const goal = await (await api.get(route)).json() as {revision: number; objective: string};
      expect(goal.objective).toBe(objective);
      const plan = ["Check the headings", "Record feedback"];
      const changed = await coreMutation(api, "patch", route, {expected_revision: goal.revision,
        objective: structured, completion_criteria, plan, active_plan_index: 1});
      expect(changed.ok(), await changed.text()).toBe(true);
      const work = overview.getByRole("list", {name: "Work in order"});
      await expect(work.locator('[aria-current="step"]')).toContainText(plan[1], {timeout: 25_000});
      await expect(instructions.getByRole("heading", {name: "Review scope", level: 4})).toBeVisible();
      await expect(instructions.getByRole("heading", {name: "Review steps", level: 5})).toBeVisible();
      await expect(instructions.locator("ol > li")).toHaveCount(3);
      await expect(instructions.locator("ul > li")).toHaveCount(2);
      await expect(instructions.locator("code").first()).toHaveText(sourcePath);
      expect(await overview.evaluate(node => node.scrollWidth <= node.clientWidth + 1)).toBe(true);
      const accessibility = await new AxeBuilder({page}).include('[aria-label="Goal overview"]').withTags(["wcag2a", "wcag2aa"]).analyze();
      expect(accessibility.violations).toEqual([]);
      await capture("structured-instructions");

      // If the browser denies copying, the original is readable and copying is retryable.
      await page.evaluate(() => {
        const copyCommand = document.execCommand.bind(document);
        document.execCommand = () => {
          document.execCommand = copyCommand;
          return false;
        };
      });
      await copy.click();
      await expect(instructions.getByRole("status")).toHaveText("Select and copy the text under Original text, or try again.");
      await expect(raw).toBeVisible();
      expect(await raw.textContent()).toBe(structured);
      await copy.click();
      await expect(instructions.getByRole("status")).toHaveText("Original text copied.");
      await expect(page.locator("body")).toHaveAttribute("data-copied-goal", structured);
      await page.reload();
      await expect(work.getByRole("listitem")).toHaveCount(2);
      await expect(overview.locator("p").filter({hasText: "Objective preview"})).toContainText("Review scope");
      await expect(paragraphs.first()).toBeHidden();

      const currentGoal = await (await api.get(route)).json() as {revision: number};
      const shortObjective = "# Review brief\n\n- Check **headings**.\n- Read `docs/help.md`.";
      const shortened = await coreMutation(api, "patch", route, {expected_revision: currentGoal.revision,
        objective: shortObjective, completion_criteria, plan, active_plan_index: 1});
      expect(shortened.ok(), await shortened.text()).toBe(true);
      await page.reload();
      await expect(instructions.getByRole("heading", {name: "Review brief", level: 4})).toBeVisible();
      await expect(instructions.locator("li > strong")).toHaveText("headings");
      await expect(instructions.locator("li > code")).toHaveText("docs/help.md");
      await expect(overview.getByText("Objective preview")).toHaveCount(0);
      await expect(copy).toBeVisible();
      if (isMobile) await summary.tap();
      else await summary.press("Enter");
      await expect(instructions.getByRole("heading", {name: "Review brief"})).toBeHidden();
      if (isMobile) await summary.tap();
      else await summary.press("Enter");
      await expect(instructions.getByRole("heading", {name: "Review brief", level: 4})).toBeVisible();
      const receipt = testInfo.outputPath("goal-brief-lan.json");
      await writeFile(receipt, JSON.stringify({origin: core.origin, bundle: entry, viewport: page.viewportSize()}));
      await testInfo.attach("goal-brief-lan", {path: receipt, contentType: "application/json"});
    } finally {
      await api.dispose();
    }
  }, [
    {name: "goal brief fixture Core", dispose: () => core ? stopCore(core) : Promise.resolve()},
    {name: "goal brief fixture model", dispose: () => new Promise<void>((resolve, reject) => {
      stub.server.close(error => error ? reject(error) : resolve());
      stub.server.closeAllConnections();
    })},
  ]);
});

test("Butler asks about all active goals across projects from the Board on production LAN Core", async ({page, isMobile}, testInfo) => {
  test.setTimeout(240_000);
  let releaseWork!: () => void;
  const holdWork = new Promise<void>(resolve => { releaseWork = resolve; });
  let releaseSecondAnswer!: () => void;
  const holdSecondAnswer = new Promise<void>(resolve => { releaseSecondAnswer = resolve; });
  const question = "What's the current status of these reviews?";
  const firstAnswer = "The release notes are ready to publish.";
  const secondAnswer = "Two documentation examples still need review.";
  const stub = await startModelStub(holdWork, Promise.resolve(), async (prompt) => {
    if (!prompt.endsWith(question)) return;
    if (prompt.includes('"Review release notes"')) return firstAnswer;
    await holdSecondAnswer;
    return secondAnswer;
  });
  const runs: Promise<unknown>[] = [];
  let core: TestCore | undefined;
  await withOwnedCleanup(async () => {
    core = await startCore();
    const api = await playwrightRequest.newContext({baseURL: `${core.origin}/api/v1/`, extraHTTPHeaders: {Authorization: `Bearer ${core.token}`}});
    try {
      await waitForCoreApi(api, 90_000);
      const create = async <T,>(route: string, data: object): Promise<T> => {
        const response = await coreMutation(api, "post", route, data);
        expect(response.ok(), await response.text()).toBe(true);
        return await response.json() as T;
      };
      const project = await create<{id: string}>("engagements", {name: "Goal selection fixture", status: "active", metadata: {}});
      const other = await create<{id: string}>("engagements", {name: "Second selection fixture", status: "active", metadata: {}});
      const provider = await create<{id: string; revision: number}>("providers", {name: "Goal selection model", provider_type: "vllm",
        endpoint: `${stub.origin}/v1`, enabled: true, is_local: true, model_allowlist: ["security-model"],
        privacy: {local_only: true, residency: [], permits_sensitive_data: false},
        metadata: {default_model: "security-model", options: {context_window: 32768}}});
      await create(`providers/${provider.id}/capabilities/verify`, {model: "security-model", expected_revision: provider.revision});
      const runtime = {backend: "provider", provider_id: provider.id, model: "security-model"};
      await create("chat/control-assistant/session", {...runtime, engagement_id: project.id});
      await create("chat/control-assistant/session", {...runtime, engagement_id: other.id});
      await create("chat/goal-conversations", {...runtime, engagement_id: other.id, title: "Proposed review",
        objective: "Review another draft", completion_criteria: ["Record review feedback"], proposed_by_butler: true});
      const titles = ["Review release notes", "Check the examples in the documentation for consistency with the draft"];
      const goals = await Promise.all(titles.map(async (title, index) => {
        const engagement_id = [project.id, other.id][index];
        const {session} = await create<{session: {id: string}}>("chat/goal-conversations", {...runtime, engagement_id,
          title, objective: title, completion_criteria: ["Record review feedback"]});
        runs.push(api.post("chat/completions", {headers: {"Idempotency-Key": `goal-selection-${session.id}`}, timeout: 230_000, data: {
          ...runtime, engagement_id, session_id: session.id, messages: [{role: "user", content: PROMPTS.held}],
          tools_enabled: false, include_knowledge: false, stream: false}}).catch(error => error));
        await expect.poll(async () => {
          const response = await api.get(`chat/session-activity?engagement_id=${engagement_id}`);
          const activity = await response.json() as {session_id: string; state: string}[];
          return activity.find(item => item.session_id === session.id)?.state;
        }, {timeout: 90_000}).toBe("working");
        const goal = await (await api.get(`chat/sessions/${session.id}/goal`)).json() as {revision: number};
        await create(`chat/sessions/${session.id}/goal/actions`, {action: "start", expected_revision: goal.revision});
        return session.id;
      }));

      const build = await (await page.request.get(`${core.origin}/web-build.json`)).json() as {assets: Record<string, string>};
      const entry = Object.keys(build.assets).find(asset => /^assets\/index-.+\.js$/.test(asset))!;
      expect(entry).toBeTruthy();
      expect(createHash("sha256").update(await (await page.request.get(`${core.origin}/${entry}`)).body()).digest("hex")).toBe(build.assets[entry]);

      await page.addInitScript(id => localStorage.setItem("nebula.engagement", id), project.id);
      await pairBrowser(page, core, "Goal selection LAN browser");
      await page.goto(`${core.origin}/butler?project=${project.id}`);
      const composer = page.getByRole("textbox", {name: "Message Butler"});
      if (isMobile) await page.getByRole("tab", {name: /^Threads/}).click({timeout: 30_000});
      await composer.fill(question, {timeout: 30_000});
      await showBoard(page);
      const board = page.getByRole("region", {name: "Status board"});
      await openBoardTools(page);
      const selectAll = board.getByRole("button", {name: "Select all active", exact: true});
      const search = board.getByRole("searchbox", {name: "Search projects and chats"});
      await search.fill(titles[0]);
      await board.getByRole("button", {name: "Select all matching active"}).click();
      const selection = board.getByRole("region", {name: "Selected goal chats"});
      await expect(selection).toContainText("1 selected");
      await search.fill("");
      await board.getByRole("button", {name: /^Second selection fixture/}).click();
      await expect(board.getByRole("checkbox", {name: `Select ${titles[1]}`, exact: true})).toBeHidden();

      const activePages = "**/api/v1/butler/board?section=active&limit=200&order=chat_id";
      await page.route(activePages, route => route.fulfill({status: 503, json: {detail: "Synthetic retryable interruption"}}), {times: 1});
      await selectAll.click();
      await expect(board.getByRole("alert")).toContainText("Retry Select all active");
      await expect(selection).toContainText("1 selected");
      if (isMobile) {
        expect((await selectAll.boundingBox())?.height).toBeGreaterThanOrEqual(44);
        await selectAll.tap();
      } else {
        await selectAll.focus();
        await selectAll.press("Enter");
      }
      await expect(selection).toContainText("2 selected");
      const ask = selection.getByRole("button", {name: "Ask Butler", exact: true});
      expect(await selection.evaluate(element => element.scrollWidth - element.clientWidth)).toBeLessThanOrEqual(1);
      expect((await new AxeBuilder({page}).include('[aria-label="Selected goal chats"]').analyze()).violations).toEqual([]);
      if (isMobile) {
        expect((await ask.boundingBox())?.height).toBeGreaterThanOrEqual(44);
        await ask.tap();
      } else {
        await ask.focus();
        await ask.press("Enter");
      }

      const attachments = page.getByRole("group", {name: "Goals in your question"});
      await expect(composer).toBeFocused();
      await expect(composer).toHaveValue(question);
      await expect(page).not.toHaveURL(/[?&]chat=/);
      await expect(selection).toBeHidden();
      await expect(attachments.getByText("About 2 goals")).toBeVisible();
      for (const title of titles) await expect(attachments.getByRole("button", {name: `Remove ${title} from the question`})).toBeVisible();

      await expect(attachments.getByText("in 2 projects")).toBeVisible();
      await page.getByRole("button", {name: "Start threads", exact: true}).click();

      const log = page.getByRole("log", {name: "Butler thread messages"});
      const combined = log.getByRole("region", {name: "Combined answer", exact: true});
      const first = combined.getByRole("region", {name: "Goal selection fixture", exact: true});
      const second = combined.getByRole("region", {name: "Second selection fixture", exact: true});
      await expect(first.getByText(firstAnswer, {exact: true})).toBeVisible({timeout: 60_000});
      await expect(second.getByText("Waiting for Butler’s reply…", {exact: true})).toBeVisible();
      const threadUrl = page.url();
      await page.reload();
      await expect(first.getByText(firstAnswer, {exact: true})).toBeVisible();
      await expect(second.getByText("Waiting for Butler’s reply…", {exact: true})).toBeVisible();
      releaseSecondAnswer();
      await expect(second.getByText(secondAnswer, {exact: true})).toBeVisible({timeout: 60_000});
      await expect(page).toHaveURL(threadUrl);
      await expect(log).toContainText(question);
      await expect(first.getByRole("button", {name: titles[0], exact: true})).toBeVisible();
      await expect(second.getByRole("button", {name: titles[1], exact: true})).toBeVisible();
      expect(await combined.evaluate(element => element.scrollWidth - element.clientWidth)).toBeLessThanOrEqual(1);
      expect((await new AxeBuilder({page}).include('[aria-label="Combined answer"]').analyze()).violations).toEqual([]);

      await second.getByRole("button", {name: "Open Second selection fixture thread"}).click();
      await expect(combined).toBeHidden();
      await expect(log.getByText(secondAnswer, {exact: true})).toBeVisible();
      await page.getByRole("button", {name: "Combined answer", exact: true}).click();
      await expect(combined.getByText(firstAnswer, {exact: true})).toBeVisible();
      await expect(combined.getByText(secondAnswer, {exact: true})).toBeVisible();
      const prompts = stub.prompts().filter(prompt => prompt.endsWith(question));
      expect(prompts).toHaveLength(2);
      for (const id of goals) expect(prompts.filter(prompt => prompt.includes(`conversation ${id}`))).toHaveLength(1);
      await testInfo.attach("goal-selection-lan", {body: JSON.stringify({
        origin: core.origin, build: entry, viewport: page.viewportSize(), project: testInfo.project.name,
        result: "Combined project replies, reload during a pending reply, project drill-down and return",
      }), contentType: "application/json"});
    } finally {
      releaseSecondAnswer();
      releaseWork();
      await api.dispose();
    }
  }, [
    {name: "Butler goal selection fixture Core", dispose: async () => { if (core) await stopCore(core); }},
    {name: "Butler goal selection model", dispose: () => stopModelStub(stub)},
    {name: "Butler goal selection work requests", dispose: async () => { await Promise.allSettled(runs); }},
  ]);
});

/*
 * Butler bulk runtime: tick a working and an idle goal chat, press Runtime,
 * move both to another provider. Core switches the idle chat at once and keeps
 * the working chat's switch pending until its turn ends; Undo puts the idle
 * chat back and withdraws the pending switch.
 */
test("Butler bulk runtime switches ticked goal chats and Undo restores them on production LAN Core", async ({page}, testInfo) => {
  test.setTimeout(420_000);
  let releaseWork!: () => void;
  const holdWork = new Promise<void>(resolve => { releaseWork = resolve; });
  const stub = await startModelStub(Promise.resolve(), holdWork);
  let core: TestCore | undefined;
  let running: Promise<unknown> | undefined;
  await withOwnedCleanup(async () => {
    core = await startCore();
    const api = await playwrightRequest.newContext({baseURL: `${core.origin}/api/v1/`, extraHTTPHeaders: {Authorization: `Bearer ${core.token}`}});
    try {
      await waitForCoreApi(api, 90_000);
      const created = await coreMutation(api, "post", "engagements", {name: "Runtime fixture", status: "active", metadata: {}});
      expect(created.ok(), await created.text()).toBe(true);
      const projectId = (await created.json() as {id: string}).id;
      const provider = async (name: string) => {
        const response = await coreMutation(api, "post", "providers", {name, provider_type: "vllm", endpoint: `${stub.origin}/v1`, enabled: true,
          is_local: true, model_allowlist: ["security-model"], privacy: {local_only: true, residency: [], permits_sensitive_data: false},
          metadata: {default_model: "security-model", options: {context_window: 32768}}});
        expect(response.ok(), await response.text()).toBe(true);
        const saved = await response.json() as {id: string; revision: number};
        const verified = await coreMutation(api, "post", `providers/${saved.id}/capabilities/verify`, {model: "security-model", expected_revision: saved.revision});
        expect(verified.ok(), await verified.text()).toBe(true);
        return saved.id;
      };
      const first = await provider("First model");
      const second = await provider("Second model");
      const goalChat = async (title: string) => {
        const response = await coreMutation(api, "post", "chat/goal-conversations", {engagement_id: projectId, backend: "provider", provider_id: first,
          model: "security-model", title, objective: `${title}: find a reproducible crash`, completion_criteria: ["A reproducible crash"]});
        expect(response.ok(), await response.text()).toBe(true);
        return (await response.json() as {session: {id: string}}).session.id;
      };
      const workId = await goalChat("Fuzz parser");
      const idleId = await goalChat("Idle triage");
      running = api.post("chat/completions", {headers: {"Idempotency-Key": `bulk-runtime-work-${Date.now()}`}, timeout: 300_000, data: {
        engagement_id: projectId, session_id: workId, provider_id: first, model: "security-model", tools_enabled: false, include_knowledge: false,
        allow_agent_messaging: false, messages: [{role: "user", content: PROMPTS.work}], stream: false}}).catch(error => error);
      await expect.poll(async () => {
        const activity = await (await api.get(`chat/session-activity?engagement_id=${projectId}`)).json() as Array<{session_id: string; state: string}>;
        return activity.find(item => item.session_id === workId)?.state ?? "";
      }, {timeout: 90_000}).toBe("working");
      // The board lists started goals: the working one runs, the other is paused.
      const goalAction = async (sessionId: string, action: string) => {
        const goal = await (await api.get(`chat/sessions/${sessionId}/goal`)).json() as {revision: number};
        const written = await coreMutation(api, "post", `chat/sessions/${sessionId}/goal/actions`, {expected_revision: goal.revision, action});
        expect(written.ok(), await written.text()).toBe(true);
      };
      await goalAction(workId, "start");
      await goalAction(idleId, "start");
      // Starting bumps the goal's revision as its first step begins; re-read until the pause lands.
      await expect.poll(async () => {
        const goal = await (await api.get(`chat/sessions/${idleId}/goal`)).json() as {revision: number; status: string};
        if (goal.status !== "running") return goal.status;
        await coreMutation(api, "post", `chat/sessions/${idleId}/goal/actions`, {expected_revision: goal.revision, action: "pause"});
        return "retry";
      }, {timeout: 60_000}).toBe("paused");
      await expect.poll(async () => {
        const activity = await (await api.get(`chat/session-activity?engagement_id=${projectId}`)).json() as Array<{session_id: string; state: string}>;
        return activity.find(item => item.session_id === idleId)?.state ?? "idle";
      }, {timeout: 90_000}).not.toBe("working");
      type Session = {provider_profile_id?: string; metadata: {pending_runtime_switch?: {status: string; binding: {provider_profile_id?: string}}}};
      const session = async (id: string) => await (await api.get(`chat-sessions/${id}`)).json() as Session;

      await page.addInitScript(id => localStorage.setItem("nebula.engagement", id), projectId);
      await pairBrowser(page, core, "Bulk runtime LAN browser");
      await page.goto(`${core.origin}/butler?project=${projectId}`);
      await expect(page.getByRole("heading", {name: "Butler", exact: true})).toBeVisible({timeout: 60_000});
      await showBoard(page);
      const board = page.getByRole("region", {name: "Status board"});
      const working = board.getByRole("article", {name: /^Fuzz parser: /});
      const idle = board.getByRole("article", {name: /^Idle triage: /});
      await expect(working).toBeVisible({timeout: 60_000});
      await expect(working).toContainText("Provider");
      // The runtime line leads with the model the chat's newest turn ran on.
      await expect(working.locator('[title^="Last turn ran on Provider · First model · security-model"]')).toBeVisible();
      await working.getByRole("checkbox", {name: "Select Fuzz parser"}).check();
      await idle.getByRole("checkbox", {name: "Select Idle triage"}).check();
      await openSelectionActions(page);
      const runtimeButton = board.getByRole("button", {name: "Runtime", exact: true});
      await runtimeButton.click();
      const panel = page.getByRole("dialog", {name: "Change runtime"});
      await expect(panel).toContainText("2 chats · 0 harness · 2 provider");
      await panel.getByRole("radio", {name: "Provider"}).click();
      await panel.getByRole("combobox", {name: "Agent", exact: true}).selectOption({label: "Second model"});
      const rows = panel.getByRole("list", {name: "Chats that switch"});
      if (await panel.getByRole("button", {name: /^Preview/}).getAttribute("aria-expanded") === "false") await panel.getByRole("button", {name: /^Preview/}).click();
      await expect(rows.getByRole("listitem").filter({hasText: "Fuzz parser"})).toContainText("After turn");
      await expect(rows.getByRole("listitem").filter({hasText: "Idle triage"})).toContainText("Now");
      await expect(rows).toContainText("First model · security-model  →  Second model · security-model");
      // The panel and its controls stay inside the viewport.
      const width = page.viewportSize()!.width;
      const box = await panel.boundingBox();
      expect(box && box.x >= 0 && box.x + box.width <= width + 1, `Change runtime fits ${width}px`).toBe(true);
      const switchButton = panel.getByRole("button", {name: "Switch 2 chats"});
      const target = await switchButton.boundingBox();
      expect(target && target.height >= 44, "Switch is a 44 px target").toBe(true);
      await testInfo.attach("bulk-runtime-panel", {body: await page.screenshot(), contentType: "image/png"});
      await switchButton.click();

      const status = board.getByRole("status").filter({hasText: /switched/});
      await expect(status).toContainText("1 switched · 1 after its turn.", {timeout: 60_000});
      await expect(idle).toContainText("Switched to Second model · security-model");
      await expect(working).toContainText("Switches to Second model · security-model when this turn ends");
      expect((await session(idleId)).provider_profile_id).toBe(second);
      const pending = (await session(workId)).metadata.pending_runtime_switch;
      expect(pending?.status).toBe("waiting_for_idle");
      expect(pending?.binding.provider_profile_id).toBe(second);
      await testInfo.attach("bulk-runtime-result", {body: await page.screenshot(), contentType: "image/png"});

      await status.getByRole("button", {name: "Undo"}).click();
      await expect(board.getByRole("status").filter({hasText: /put back/})).toContainText("2 put back.", {timeout: 60_000});
      expect((await session(idleId)).provider_profile_id).toBe(first);
      expect((await session(workId)).metadata.pending_runtime_switch).toBeUndefined();
      // A held card still names the model the chat last used, ahead of the project.
      const held = await coreMutation(api, "post", `engagements/${projectId}/holds`, {session_ids: [idleId]});
      expect(held.ok(), await held.text()).toBe(true);
      const heldCard = board.getByRole("article", {name: /^Idle triage: Held/});
      await expect(heldCard).toBeVisible({timeout: 60_000});
      const heldRuntime = heldCard.locator('[title*="Provider · First model · security-model"]');
      await expect(heldRuntime).toBeVisible();
      await expect(heldRuntime).toHaveText(/^Providersecurity-model/);
      const metaBox = await heldRuntime.boundingBox();
      const cardBox = await heldCard.boundingBox();
      expect(metaBox && cardBox && metaBox.x + metaBox.width <= cardBox.x + cardBox.width + 1, "runtime line stays inside the held card").toBe(true);
      await testInfo.attach("held-card-model", {body: await heldCard.screenshot(), contentType: "image/png"});
      await testInfo.attach("bulk-runtime-lan", {body: JSON.stringify({origin: core.origin, build: "production", project: testInfo.project.name, viewport: page.viewportSize(),
        result: "Two ticked goal chats opened Change runtime with a per-chat preview (Now for the idle chat, After turn for the working one); Switch 2 chats moved the idle chat to the second provider at once and left the working chat's switch pending in Core; Undo put the idle chat back and withdrew the pending switch."}), contentType: "application/json"});
    } finally {
      await api.dispose();
    }
  }, [
    {name: "release held chat", dispose: async () => { releaseWork(); await running; }},
    {name: "model stub", dispose: () => stopModelStub(stub)},
    {name: "bulk runtime fixture Core", dispose: async () => { if (core) await stopCore(core); }},
  ]);
});

test("Butler edits a previous message and resends it on production LAN Core", async ({page}, testInfo) => {
  test.setTimeout(240_000);
  let releaseAnswer!: () => void;
  const holdAnswer = new Promise<void>(resolve => { releaseAnswer = resolve; });
  const stub = await startModelStub(holdAnswer, Promise.resolve());
  let core: TestCore | undefined;
  await withOwnedCleanup(async () => {
    core = await startCore();
    const api = await playwrightRequest.newContext({baseURL: `${core.origin}/api/v1/`, extraHTTPHeaders: {Authorization: `Bearer ${core.token}`}});
    try {
      await waitForCoreApi(api, 90_000);
      const create = async (route: string, data: object) => {
        const result = await coreMutation(api, "post", route, data);
        expect(result.ok(), await result.text()).toBe(true);
        return await result.json();
      };
      const project = await create("engagements", {name: "Message edit fixture", status: "active", metadata: {}});
      const provider = await create("providers", {name: "Edit fixture model", provider_type: "vllm", endpoint: `${stub.origin}/v1`,
        enabled: true, is_local: true, model_allowlist: ["security-model"],
        privacy: {local_only: true, residency: [], permits_sensitive_data: false}, metadata: {default_model: "security-model", options: {context_window: 131072}}});
      await create(`providers/${provider.id}/capabilities/verify`, {model: "security-model", expected_revision: provider.revision});
      const runtime = {engagement_id: project.id, backend: "provider", provider_id: provider.id, model: "security-model"};
      await create("chat/control-assistant/session", runtime);
      // The name Butler gives the thread after its first answer (the model stub returns this one).
      const title = "Synthetic chat";
      const thread = await create("chat/control-assistant/session", {...runtime, title, thread: true});
      const goal = await create("chat/goal-conversations", {...runtime, title: "Review release notes", objective: "Review the synthetic release notes",
        completion_criteria: ["Record review feedback"]});
      const goalPrefix = `About the chat "Review release notes" (conversation ${goal.session.id} in this project).\n\n`;
      const initial = "Summarize this week.";
      const original = "Is the draft ready?";
      const later = "List the reviewers.";
      for (const content of [initial, goalPrefix + original, later]) {
        await create("chat/completions", {...runtime, control_assistant: true, session_id: thread.id, stream: false,
          tools_enabled: false, include_knowledge: false, messages: [{role: "user", content}]});
      }
      type Saved = {id: string; role: string; content: string; metadata: {retracted_at?: string}};
      const read = async (replaced = false) => {
        const response = await api.get(`chat/sessions/${thread.id}/messages?include_replaced=${replaced}`);
        expect(response.ok(), await response.text()).toBe(true);
        return (await response.json() as Saved[]).filter(item => item.role === "user" || item.role === "assistant");
      };
      const before = await read();

      const build = await (await page.request.get(`${core.origin}/web-build.json`)).json() as {assets: Record<string, string>};
      const entry = Object.keys(build.assets).find(asset => /^assets\/index-.+\.js$/.test(asset))!;
      expect(entry).toBeTruthy();
      expect(createHash("sha256").update(await (await page.request.get(`${core.origin}/${entry}`)).body()).digest("hex")).toBe(build.assets[entry]);

      await page.addInitScript(id => localStorage.setItem("nebula.engagement", id), project.id);
      await pairBrowser(page, core, "Butler message edit LAN browser");
      await page.goto(`${core.origin}/butler?tab=threads&project=${project.id}`);
      await page.getByRole("navigation", {name: "Butler threads"}).getByRole("button", {name: new RegExp(title)}).click();
      const log = page.getByRole("log", {name: "Butler thread messages"});
      const edit = log.getByRole("button", {name: "Edit message", exact: true}).nth(1);
      await expect(edit).toBeEnabled({timeout: 30_000});
      expect((await edit.boundingBox())?.width).toBeGreaterThanOrEqual(44);
      expect((await edit.boundingBox())?.height).toBeGreaterThanOrEqual(44);
      await edit.focus();
      await edit.press("Enter");
      const editor = log.getByRole("textbox", {name: "Edit message"});
      await expect(editor).toBeFocused();
      await expect(editor).toHaveValue(original);
      await editor.fill("Unsaved wording");
      await editor.press("Escape");
      await expect(edit).toBeFocused();
      await expect(log.getByText(original)).toBeVisible();
      expect(await read()).toEqual(before);

      await edit.click();
      await editor.fill(PROMPTS.held);
      const pane = page.getByRole("region", {name: `Thread: ${title}`});
      expect(await pane.evaluate(element => element.scrollWidth - element.clientWidth)).toBeLessThanOrEqual(1);
      expect((await new AxeBuilder({page}).include('[role="log"][aria-label="Butler thread messages"]').analyze()).violations).toEqual([]);
      const rewind = `**/chat/sessions/${thread.id}/rewind`;
      await page.route(rewind, route => route.fulfill({status: 409, json: {detail: "Retryable fixture conflict"}}), {times: 1});
      await log.getByRole("button", {name: "Send edited message"}).click();
      await expect(log.getByRole("alert")).toContainText("Retryable fixture conflict");
      await expect(editor).toHaveValue(PROMPTS.held);
      expect(await read()).toEqual(before);

      await page.route("**/api/v1/chat/completions", route => route.fulfill({status: 422, json: {detail: "Fixture rejected the send"}}), {times: 1});
      await log.getByRole("button", {name: "Send edited message"}).click();
      await expect(log.getByRole("button", {name: "Retry send"})).toBeEnabled({timeout: 30_000});
      expect((await read()).map(item => item.content)).toEqual(before.slice(0, 2).map(item => item.content));
      await expect(editor).toHaveValue(PROMPTS.held);
      await log.getByRole("button", {name: "Retry send"}).click();
      await expect.poll(() => stub.prompts().filter(prompt => prompt === goalPrefix + PROMPTS.held).length, {timeout: 30_000}).toBe(1);

      await page.reload();
      await expect.poll(() => new URL(page.url()).searchParams.get("thread")).toBe(thread.id);
      await expect(log.getByText(PROMPTS.held)).toBeVisible({timeout: 30_000});
      await expect(log.getByRole("button", {name: "Review release notes"})).toBeVisible();
      releaseAnswer();
      await expect(log.getByText(ANSWERS.held, {exact: true})).toBeVisible({timeout: 60_000});
      await expect(log.getByText(later, {exact: true})).toHaveCount(0);
      await expect.poll(async () => (await read()).map(item => item.content)).toEqual([initial, before[1].content, goalPrefix + PROMPTS.held, ANSWERS.held]);
      expect((await read(true)).filter(item => item.metadata.retracted_at).map(item => item.id)).toEqual(before.slice(2).map(item => item.id));
      await testInfo.attach("butler-edit-lan", {contentType: "application/json", body: JSON.stringify({
        origin: core.origin, build: "production", asset: entry, assetSha256: build.assets[entry], profile: testInfo.project.name, viewport: page.viewportSize(),
      })});
    } finally {
      await api.dispose();
    }
  }, [
    {name: "release edited Butler answer", dispose: async () => releaseAnswer()},
    {name: "model stub", dispose: () => stopModelStub(stub)},
    {name: "Butler message edit Core", dispose: async () => { if (core) await stopCore(core); }},
  ]);
});

test("Butler side chats branch a thread and carry noted excerpts on production LAN Core", async ({page, isMobile}, testInfo) => {
  test.setTimeout(240_000);
  const seed = "SIDE-SEED Why did the parser goal stall?";
  const finding = "The helper exits 412 ms after spawn, before the harness attaches.";
  const sideQuestion = "SIDE-QUESTION How would we prove the race?";
  const note = "Compare this with the 90 ms runs";
  const stub = await startModelStub(Promise.resolve(), Promise.resolve(), async prompt => prompt.includes(seed) ? finding : undefined);
  let core: TestCore | undefined;
  await withOwnedCleanup(async () => {
    core = await startCore();
    const api = await playwrightRequest.newContext({baseURL: `${core.origin}/api/v1/`, extraHTTPHeaders: {Authorization: `Bearer ${core.token}`}});
    try {
      await waitForCoreApi(api, 90_000);
      const create = async (route: string, data: object) => {
        const result = await coreMutation(api, "post", route, data);
        expect(result.ok(), await result.text()).toBe(true);
        return await result.json();
      };
      const project = await create("engagements", {name: "Side chat fixture", status: "active", metadata: {}});
      const provider = await create("providers", {name: "Side chat fixture model", provider_type: "vllm", endpoint: `${stub.origin}/v1`,
        enabled: true, is_local: true, model_allowlist: ["security-model"],
        privacy: {local_only: true, residency: [], permits_sensitive_data: false}, metadata: {default_model: "security-model", options: {context_window: 131072}}});
      await create(`providers/${provider.id}/capabilities/verify`, {model: "security-model", expected_revision: provider.revision});
      const runtime = {engagement_id: project.id, backend: "provider", provider_id: provider.id, model: "security-model"};
      await create("chat/control-assistant/session", runtime);
      const title = "Parser stall";
      const thread = await create("chat/control-assistant/session", {...runtime, title, thread: true});
      await create("chat/completions", {...runtime, control_assistant: true, session_id: thread.id, stream: false,
        tools_enabled: false, include_knowledge: false, messages: [{role: "user", content: seed}]});
      type Saved = {role: string; content: string};
      const read = async (sessionId: string) => {
        const response = await api.get(`chat/sessions/${sessionId}/messages`);
        expect(response.ok(), await response.text()).toBe(true);
        return (await response.json() as Saved[]).filter(item => item.role === "user" || item.role === "assistant");
      };
      type Listed = {session_id: string; title: string; side_of: string | null; inherited_message_count: number | null};
      const listed = async () => (await (await api.get("butler/threads")).json() as {items: Listed[]}).items;

      const build = await (await page.request.get(`${core.origin}/web-build.json`)).json() as {assets: Record<string, string>};
      const entry = Object.keys(build.assets).find(asset => /^assets\/index-.+\.js$/.test(asset))!;
      expect(createHash("sha256").update(await (await page.request.get(`${core.origin}/${entry}`)).body()).digest("hex")).toBe(build.assets[entry]);

      await page.addInitScript(id => localStorage.setItem("nebula.engagement", id), project.id);
      await pairBrowser(page, core, "Butler side chat LAN browser");
      await page.goto(`${core.origin}/butler?tab=threads&project=${project.id}&thread=${thread.id}`);
      const log = page.getByRole("log", {name: "Butler thread messages"});
      await expect(log.getByText(finding)).toBeVisible({timeout: 30_000});

      // Start a side chat from the thread header: Core copies the thread and opens it as a tab.
      const branch = page.getByRole("button", {name: "Start a side chat"});
      expect((await branch.boundingBox())?.height).toBeGreaterThanOrEqual(isMobile ? 44 : 32);
      await branch.click();
      const tabs = page.getByRole("tablist", {name: "Thread and side chats"});
      await expect(tabs.getByRole("tab", {selected: true})).not.toHaveText("Main thread", {timeout: 30_000});
      await expect(tabs.getByRole("tab", {name: "Main thread"})).toBeVisible();
      await expect(page.getByText("2 earlier messages copied")).toBeVisible({timeout: 30_000});
      await expect.poll(async () => (await listed()).filter(item => item.side_of === thread.id).length, {timeout: 30_000}).toBe(1);
      const side = (await listed()).find(item => item.side_of === thread.id)!;
      expect(side.inherited_message_count).toBe(2);
      await expect.poll(() => new URL(page.url()).searchParams.get("thread")).toBe(side.session_id);

      // Highlight part of the copied answer and add it to Butler with a note.
      const answer = log.getByText(finding);
      const highlight = () => answer.evaluate((element, text) => {
        const node = [...element.querySelectorAll("*"), element].flatMap(item => [...item.childNodes]).find(child => child.nodeType === Node.TEXT_NODE && child.textContent?.includes(text))!;
        const start = node.textContent!.indexOf(text);
        const range = document.createRange();
        range.setStart(node, start);
        range.setEnd(node, start + text.length);
        const selection = document.getSelection()!;
        selection.removeAllRanges();
        selection.addRange(range);
        element.dispatchEvent(new PointerEvent("pointerup", {bubbles: true}));
      }, "412 ms after spawn");
      await highlight();
      await page.getByRole("toolbar", {name: "Selected text actions"}).getByRole("button", {name: "Add to Butler…"}).click();
      const noteBox = page.getByRole("textbox", {name: "Your note on this excerpt"});
      await expect(noteBox).toBeFocused();
      const noteCard = page.getByRole("form", {name: "Add to Butler with a note"});
      await noteCard.screenshot({path: testInfo.outputPath("butler-note-empty.png")});
      await noteBox.fill(note);
      await noteCard.screenshot({path: testInfo.outputPath("butler-note-filled.png")});
      await noteBox.press("Enter");
      const pack = page.getByRole("group", {name: "Selected context for Butler"});
      // Annotations wait folded in one row until opened.
      const fold = pack.getByRole("button", {name: /^1 annotation\b/});
      await expect(fold).toHaveAttribute("aria-expanded", "false");
      await expect(pack.getByText(note)).toHaveCount(0);
      expect((await fold.boundingBox())?.height).toBeGreaterThanOrEqual(isMobile ? 44 : 32);
      await page.screenshot({path: testInfo.outputPath("butler-annotations-folded.png")});
      await fold.click();
      await expect(fold).toHaveAttribute("aria-expanded", "true");
      await page.screenshot({path: testInfo.outputPath("butler-annotations-open.png")});
      await expect(pack.getByText(note)).toBeVisible();
      await expect(pack.getByText("412 ms after spawn")).toBeVisible();
      expect((await new AxeBuilder({page}).include('[aria-label="Selected context for Butler"]').analyze()).violations).toEqual([]);

      const composer = page.getByRole("textbox", {name: "Message Butler"});
      await expect(composer).toHaveAttribute("placeholder", "Reply in this thread");
      await composer.fill(sideQuestion);
      await page.getByRole("button", {name: "Send reply"}).click();
      await expect.poll(() => stub.prompts().find(prompt => prompt.includes(sideQuestion)) ?? "", {timeout: 60_000})
        .toContain(`412 ms after spawn\n"""\nOperator's note on this excerpt: ${note}`);
      await expect(log.getByText(note)).toBeVisible({timeout: 30_000});
      await expect(log.getByRole("separator")).toHaveText("This side chat");
      // The side chat ran on its own: the thread keeps its two messages.
      await expect.poll(async () => (await read(side.session_id)).length, {timeout: 60_000}).toBe(4);
      expect((await read(thread.id)).map(item => item.content)).toEqual([seed, finding]);

      // The side chat and its tab survive a reload.
      await page.reload();
      await expect(tabs.getByRole("tab", {selected: true})).not.toHaveText("Main thread", {timeout: 30_000});
      await expect(log.getByText(note)).toBeVisible({timeout: 30_000});
      const pane = page.getByRole("region", {name: /^Thread: /});
      expect(await pane.evaluate(element => element.scrollWidth - element.clientWidth)).toBeLessThanOrEqual(1);
      await page.screenshot({path: testInfo.outputPath("butler-side-chat.png")});

      // A noted excerpt is a message on its own: no typed words needed.
      const loneNote = "The helper is already running here";
      await highlight();
      await page.getByRole("toolbar", {name: "Selected text actions"}).getByRole("button", {name: "Add to Butler…"}).click();
      await noteBox.fill(loneNote);
      await noteBox.press("Enter");
      // Sending the last set folded the row again.
      await expect(fold).toHaveAttribute("aria-expanded", "false");
      await expect(pack.getByText(loneNote)).toHaveCount(0);
      await expect(composer).toHaveValue("");
      await page.getByRole("button", {name: "Send reply"}).click();
      await expect.poll(() => stub.prompts().find(prompt => prompt.includes(loneNote)) ?? "", {timeout: 60_000})
        .toMatch(new RegExp(`412 ms after spawn\\n"""\\nOperator's note on this excerpt: ${loneNote}\\s*$`));
      await expect(log.getByText(loneNote)).toBeVisible({timeout: 30_000});
      await expect(pack).toHaveCount(0);
      await expect.poll(async () => (await read(side.session_id)).length, {timeout: 60_000}).toBe(6);

      // × archives the side chat and returns to the main thread.
      await tabs.getByRole("button", {name: /^Archive side chat /}).click();
      await expect.poll(() => new URL(page.url()).searchParams.get("thread"), {timeout: 30_000}).toBe(thread.id);
      await expect(tabs).toHaveCount(0, {timeout: 30_000});
      await expect.poll(async () => (await listed()).some(item => item.session_id === side.session_id), {timeout: 30_000}).toBe(false);
      await testInfo.attach("butler-side-chat-lan", {contentType: "application/json", body: JSON.stringify({
        origin: core.origin, build: "production", asset: entry, assetSha256: build.assets[entry], profile: testInfo.project.name, viewport: page.viewportSize(),
      })});
    } finally {
      await api.dispose();
    }
  }, [
    {name: "model stub", dispose: () => stopModelStub(stub)},
    {name: "Butler side chat Core", dispose: async () => { if (core) await stopCore(core); }},
  ]);
});

test("Butler coordinates selected goals and turns coordination off on production LAN Core", async ({page, isMobile}, testInfo) => {
  test.setTimeout(180_000);
  const stub = await startModelStub(Promise.resolve(), Promise.resolve());
  let core: TestCore | undefined;
  let releaseBoardRead!: () => void;
  const deferredBoardRead = new Promise<void>((resolve) => { releaseBoardRead = resolve; });
  await withOwnedCleanup(async () => {
    core = await startCore();
    const api = await playwrightRequest.newContext({baseURL: `${core.origin}/api/v1/`, extraHTTPHeaders: {Authorization: `Bearer ${core.token}`}});
    try {
      await waitForCoreApi(api, 90_000);
      const create = async <T,>(route: string, data: object): Promise<T> => {
        const response = await coreMutation(api, "post", route, data);
        expect(response.ok(), await response.text()).toBe(true);
        return await response.json() as T;
      };
      const project = await create<{id: string}>("engagements", {name: "Welcome flow", status: "active"});
      const provider = await create<{id: string; revision: number}>("providers", {
        name: "Coordination fixture", provider_type: "vllm", endpoint: `${stub.origin}/v1`, enabled: true,
        is_local: true, model_allowlist: ["security-model"], metadata: {default_model: "security-model"},
      });
      await create(`providers/${provider.id}/capabilities/verify`, {model: "security-model", expected_revision: provider.revision});
      const titles = ["Review welcome copy", "Check keyboard focus"];
      for (const title of titles) {
        const {session} = await create<{session: {id: string}}>("chat/goal-conversations", {
          backend: "provider", provider_id: provider.id, model: "security-model", engagement_id: project.id,
          title, objective: title, completion_criteria: ["Record findings"], step_budget: 2,
        });
        const route = `chat/sessions/${session.id}/goal`;
        const goal = await (await api.get(route)).json() as {revision: number};
        await create(`${route}/actions`, {action: "start", expected_revision: goal.revision});
        await expect.poll(async () => {
          const latest = await (await api.get(route)).json() as {revision: number; status: string};
          if (latest.status === "running") {
            await coreMutation(api, "post", `${route}/actions`, {action: "pause", expected_revision: latest.revision});
          }
          return latest.status;
        }, {timeout: 45_000}).toBe("paused");
      }

      const build = await (await page.request.get(`${core.origin}/web-build.json`)).json() as {assets: Record<string, string>};
      const entry = Object.keys(build.assets).find(asset => /^assets\/index-.+\.js$/.test(asset));
      expect(entry).toBeTruthy();
      expect(createHash("sha256").update(await (await page.request.get(`${core.origin}/${entry}`)).body()).digest("hex")).toBe(build.assets[entry!]);
      await testInfo.attach("LAN build", {body: JSON.stringify({origin: core.origin, digest: build.assets[entry!]}), contentType: "application/json"});

      await page.addInitScript(id => localStorage.setItem("nebula.engagement", id), project.id);
      await pairBrowser(page, core, "Coordination browser");
      await page.goto(`${core.origin}/butler?project=${project.id}`);
      await showBoard(page);
      const board = page.getByRole("region", {name: "Status board"});
      const idle = board.getByRole("button", {name: /^Idle/});
      if (await idle.getAttribute("aria-expanded") === "false") await idle.click();
      for (const title of titles) await board.getByRole("checkbox", {name: `Select ${title}`, exact: true}).check({timeout: 30_000});
      const coordinate = board.getByRole("button", {name: "Coordinate", exact: true});
      if (isMobile) await coordinate.tap();
      else await coordinate.press("Enter");
      let dialog = page.getByRole("dialog", {name: "Turn on coordination"});
      await expect(dialog).toContainText(titles[0]);
      await expect(dialog).toContainText(titles[1]);
      let readWaiting = false;
      await page.route("**/api/v1/butler/board", async route => {
        readWaiting = true;
        await deferredBoardRead;
        await route.continue();
      }, {times: 1});
      await page.route("**/api/v1/butler/coordination/*", route => route.fulfill({
        status: 503, json: {detail: "Synthetic coordination interruption"},
      }), {times: 1});
      await dialog.getByRole("button", {name: "Turn on coordination"}).click();
      await expect(board.getByRole("alert")).toContainText("Synthetic coordination interruption");
      await expect.poll(() => readWaiting).toBe(true);
      await coordinate.click();
      await dialog.getByRole("button", {name: "Turn on coordination"}).click();
      const group = board.getByRole("region", {name: "Coordinated goals"});
      for (const title of titles) await expect(group.getByText(title, {exact: true})).toBeVisible({timeout: 30_000});
      releaseBoardRead();
      await page.reload();
      await showBoard(page);
      await expect(group).toContainText("2 goals", {timeout: 30_000});
      const toggle = group.getByRole("button", {name: /^Coordinated goals/});
      expect((await toggle.boundingBox())?.height).toBeGreaterThanOrEqual(44);
      await toggle.click();
      await expect(toggle).toHaveAttribute("aria-expanded", "false");
      await toggle.click();
      expect(await board.evaluate(element => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
      const violations = await new AxeBuilder({page}).include('[aria-label="Coordinated goals"]').analyze();
      expect(violations.violations).toEqual([]);
      await group.getByRole("button", {name: "Manage coordination"}).click();
      await page.getByRole("dialog", {name: "Manage coordination"}).getByRole("button", {name: "Turn off coordination"}).click();
      dialog = page.getByRole("dialog", {name: "Turn off coordination?"});
      await dialog.getByRole("button", {name: "Turn off coordination"}).click();
      await expect(group).toHaveCount(0, {timeout: 30_000});
      await page.reload();
      await showBoard(page);
      await expect(board.getByRole("button", {name: /^Idle/})).toBeVisible({timeout: 30_000});
      await expect(group).toHaveCount(0);
    } finally {
      releaseBoardRead();
      await api.dispose();
    }
  }, [
    {name: "coordination LAN Core", dispose: async () => { if (core) await stopCore(core); }},
    {name: "coordination mock model", dispose: () => new Promise<void>((resolve, reject) => stub.server.close(error => error ? reject(error) : resolve()))},
  ]);
});

test("Butler stage notes show Butler-written summaries and refresh in a project snapshot", async ({page}, testInfo) => {
  test.setTimeout(150_000);
  const core = await startCore();
  const prompt = "Refresh the stage notes for this project.";
  let writeArguments: Record<string, unknown> = {};
  let toolResults: unknown[] = [];
  const stub = await startModelStub(Promise.resolve(), Promise.resolve(), undefined, (question, replies) => {
    if (!question.includes(prompt)) return undefined;
    toolResults = replies;
    const operation = "nebula.work.set_stage_summaries";
    if (replies.length === 0) return {name: "nebula_capabilities_describe", arguments: {operation}};
    if (replies.length === 1) return {name: "nebula_capabilities_change", arguments: {operation, arguments: writeArguments}};
    return undefined;
  });
  const api = await playwrightRequest.newContext({
    baseURL: `${core.origin}/api/v1/`,
    extraHTTPHeaders: {Authorization: `Bearer ${core.token}`},
  });
  await withOwnedCleanup(async () => {
    await waitForCoreApi(api);
    const fixtureBuild = await readFile(path.resolve(import.meta.dirname, "../dist/web-build.json"), "utf8");
    const servedBuild = await page.request.get(`${core.origin}/web-build.json`);
    expect(servedBuild.ok()).toBe(true);
    expect(await servedBuild.json()).toEqual(JSON.parse(fixtureBuild));
    await testInfo.attach("LAN build", {body: JSON.stringify({origin: core.origin, viewport: page.viewportSize(), build: JSON.parse(fixtureBuild).builtAt}), contentType: "application/json"});

    const setup = async (method: "post" | "patch", url: string, data: unknown) => {
      const response = await coreMutation(api, method, url, data);
      expect(response.ok(), await response.text()).toBe(true);
      return await response.json() as {id: string; revision: number};
    };
    const parent = await setup("post", "engagements", {name: "Sample tools", status: "active"});
    const child = await setup("post", "engagements", {name: "Sample archive project", status: "active"});
    await setup("patch", "work/projects", {project_ids: [child.id], parent_engagement_id: parent.id});
    await setup("patch", `engagements/${parent.id}/work/stages`, {stages: [
      {key: "build", label: "Development"}, {key: "review", label: "Review"},
    ]});
    const workUrl = `engagements/${child.id}/work`;
    const tool = await setup("post", workUrl, {title: "Archive indexer", description: "Builds a searchable catalog of archived files.", stage: "build", status: "in_progress"});
    await setup("post", `${workUrl}/${tool.id}/updates`, {summary: "Indexes archive filenames for search."});
    await setup("post", workUrl, {title: "Archive filter", stage: "build", status: "ready"});
    const provider = await setup("post", "providers", {name: "Stage notes model", provider_type: "vllm",
      endpoint: `${stub.origin}/v1`, enabled: true, is_local: true, model_allowlist: ["security-model"],
      privacy: {local_only: true, residency: [], permits_sensitive_data: false},
      metadata: {default_model: "security-model", options: {context_window: 131072}}});
    await setup("post", `providers/${provider.id}/capabilities/verify`, {model: "security-model", expected_revision: provider.revision});
    const runtime = {engagement_id: child.id, backend: "provider", provider_id: provider.id, model: "security-model"};
    await setup("post", "chat/control-assistant/session", runtime);
    const thread = await setup("post", "chat/control-assistant/session", {...runtime, title: "Stage notes", thread: true});
    const refreshNotes = async (summaries: Record<string, string>) => {
      const project = await (await api.get(`engagements/${child.id}`)).json() as {revision: number};
      writeArguments = {expected_revision: project.revision, summaries};
      await setup("post", "chat/completions", {...runtime, control_assistant: true, session_id: thread.id,
        stream: false, tools_enabled: true, include_knowledge: false, messages: [{role: "user", content: prompt}]});
      const saved = await api.get(`engagements/${child.id}/work-stage-notes`);
      expect(saved.ok(), await saved.text()).toBe(true);
      expect(await saved.json(), JSON.stringify(toolResults)).toEqual(expect.arrayContaining(
        Object.entries(summaries).map(([key, note]) => expect.objectContaining({key, note})),
      ));
    };

    await pairBrowser(page, core, "Stage notes browser");
    await page.goto(`${core.origin}/butler`);
    const more = page.getByRole("tab", {name: "More"});
    await expect(page.getByRole("heading", {name: "Butler", exact: true})).toBeVisible();
    if (await more.isVisible()) await more.click();
    await page.getByRole("button", {name: "Project snapshots", exact: true}).click();
    const snapshot = page.getByRole("button", {name: "Sample archive project: open Project Snapshot"});
    const dialog = page.getByRole("dialog", {name: "Project Snapshot"});
    const notes = dialog.getByRole("region", {name: "Stage notes"});

    let failRead = true;
    await page.route(`**/engagements/${child.id}/work-stage-notes`, async (route) => {
      if (failRead) await route.fulfill({status: 500, json: {detail: "Stage notes test failure"}});
      else await route.continue();
    });
    await snapshot.click();
    const retry = notes.getByRole("button", {name: "Retry stage notes"});
    await expect(retry).toBeVisible();
    failRead = false;
    await retry.focus();
    await retry.press("Enter");
    await expect(notes.getByRole("listitem")).toHaveCount(2);
    await expect(notes.getByRole("listitem").nth(0)).toHaveText(/Development.*Butler hasn’t summarized this stage yet/);
    const development = "The archive indexer catalogs file names while the archive filter narrows search results.";
    const review = "Review is waiting for the archive tools to be ready.";
    await refreshNotes({build: development, review});
    await expect(notes.getByRole("listitem").nth(0)).toHaveText(`Development${development}`);
    await expect(notes.getByRole("listitem").nth(1)).toHaveText(`Review${review}`);

    const checkIn = "Now records file sizes for search results.";
    await setup("post", `${workUrl}/${tool.id}/updates`, {summary: checkIn});
    await expect(dialog.getByRole("region", {name: "Current progress"}).getByText(checkIn)).toBeVisible();
    await expect(notes.getByText(checkIn)).toHaveCount(0);
    const updated = "The archive indexer now captures file sizes, and the archive filter is queued.";
    await refreshNotes({build: updated});
    await expect(notes.getByText(updated)).toBeVisible();
    await expect(notes.getByText(review)).toBeVisible();
    expect(await notes.evaluate((node) => node.scrollWidth)).toBeLessThanOrEqual(await notes.evaluate((node) => node.clientWidth));
    expect((await new AxeBuilder({page}).include('[aria-label="Stage notes"]').analyze()).violations).toEqual([]);
    await page.reload();
    await snapshot.click();
    await expect(notes.getByText(updated)).toBeVisible();
    await expect(notes.getByText(review)).toBeVisible();
  }, [
    {name: "stage notes request context", dispose: () => api.dispose()},
    {name: "stage notes Core", dispose: () => stopCore(core)},
    {name: "stage notes model", dispose: () => stopModelStub(stub)},
  ]);
});

test("Butler goal card hover shows the goal's plan, criteria and budget on production LAN Core", async ({page, isMobile}, testInfo) => {
  test.skip(isMobile, "Touch screens keep tap-to-expand; the hover panel is desktop-only.");
  test.setTimeout(150_000);
  const stub = await startModelStub(Promise.resolve(), Promise.resolve());
  let core: TestCore | undefined;
  await withOwnedCleanup(async () => {
    core = await startCore();
    const api = await playwrightRequest.newContext({baseURL: `${core.origin}/api/v1/`, extraHTTPHeaders: {Authorization: `Bearer ${core.token}`}});
    try {
      await waitForCoreApi(api, 60_000);
      const create = async <T,>(route: string, data: object): Promise<T> => {
        const response = await coreMutation(api, "post", route, data);
        expect(response.ok(), await response.text()).toBe(true);
        return await response.json() as T;
      };
      const project = await create<{id: string}>("engagements", {name: "Goal hover fixture", status: "active", metadata: {}});
      const provider = await create<{id: string; revision: number}>("providers", {name: "Goal hover fixture model", provider_type: "vllm",
        endpoint: `${stub.origin}/v1`, enabled: true, is_local: true, model_allowlist: ["security-model"],
        privacy: {local_only: true, residency: [], permits_sensitive_data: false},
        metadata: {default_model: "security-model", options: {context_window: 32768}}});
      await create(`providers/${provider.id}/capabilities/verify`, {model: "security-model", expected_revision: provider.revision});
      const title = "Triage the parser crashes";
      // Shaped like live goals: several long paragraphs and many long criteria.
      const paragraph = "Triage the parser crashes from last night's fuzz run and rank them by exploitability. Bind the exact binary by path, SHA-256 and UUID in a committed artifact before any result, and label every result with that build.";
      const objective = [paragraph, `TARGET: ${paragraph}`, `WHY: ${paragraph}`, `STANDING NOTES: ${paragraph}`].join("\n\n");
      const completion_criteria = [
        "Every unique crash is classified with its stack, the input that triggers it and the exact build it was reproduced on, recorded in the coverage ledger",
        "A ranked summary is written",
        "Each memory-safety crash has a minimised reproducer committed under the project with its sha256",
        "Non-reproducing crashes are listed with the attempts made and the reason they were dropped",
        "A second model reviews the ranking",
        "The summary is posted to Butler",
      ];
      const plan = ["Deduplicate crashes by stack", "Reproduce each unique crash", "Rank and summarise"];
      const {session} = await create<{session: {id: string}}>("chat/goal-conversations", {backend: "provider", provider_id: provider.id, model: "security-model",
        engagement_id: project.id, title, objective, completion_criteria, proposed_by_butler: true});
      const route = `chat/sessions/${session.id}/goal`;
      const goal = await (await api.get(route)).json() as {revision: number};
      const changed = await coreMutation(api, "patch", route, {expected_revision: goal.revision, objective, completion_criteria, plan, active_plan_index: 1, token_budget: 500_000});
      expect(changed.ok(), await changed.text()).toBe(true);

      await page.addInitScript(id => localStorage.setItem("nebula.engagement", id), project.id);
      await pairBrowser(page, core, "Goal hover LAN browser");
      await page.goto(`${core.origin}/butler?project=${project.id}`);
      await showBoard(page);
      const board = page.getByRole("region", {name: "Status board"});
      const card = board.getByRole("article", {name: new RegExp(`^${title}:`)});
      const summary = card.locator("button[aria-expanded]");
      await summary.hover();
      const panel = page.getByRole("tooltip").filter({hasText: "Done when"});
      await expect(panel).toBeVisible();
      await expect(summary).toHaveAttribute("aria-describedby", await panel.getAttribute("id") ?? "");
      // Paragraphs stay apart, nothing is cut, and every criterion is listed.
      const prose = panel.locator("section").first().locator("p");
      await expect(prose).toHaveCount(4);
      await expect(prose.first()).toHaveText(paragraph);
      await expect(panel.getByRole("heading", {name: "Done when · 6"})).toBeVisible();
      await expect(panel.locator("ul > li")).toHaveCount(6);
      await expect(panel.locator('[aria-current="step"]')).toHaveText(plan[1]);
      await expect(panel).toContainText("Plan · step 2 of 3");
      for (const entry of completion_criteria) await expect(panel).toContainText(entry);
      await expect(panel).toContainText("0 / 500k");
      // Beside the card, inside the viewport, without covering the card.
      const viewport = page.viewportSize()!;
      const own = (await panel.boundingBox())!;
      const box = (await card.boundingBox())!;
      expect(own.x).toBeGreaterThanOrEqual(0);
      expect(own.y).toBeGreaterThanOrEqual(0);
      expect(own.x + own.width).toBeLessThanOrEqual(viewport.width);
      expect(own.y + own.height).toBeLessThanOrEqual(viewport.height);
      expect(own.x >= box.x + box.width || own.x + own.width <= box.x || own.y >= box.y + box.height).toBe(true);
      // Visible means on top: nothing in Butler mode covers the panel's centre.
      expect(await panel.evaluate(node => {
        const rect = node.getBoundingClientRect();
        return node.contains(document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2));
      })).toBe(true);
      const accessibility = await new AxeBuilder({page}).include('[data-testid="goal-peek"]').withTags(["wcag2a", "wcag2aa"]).analyze();
      expect(accessibility.violations).toEqual([]);
      const screenshot = testInfo.outputPath("goal-hover.png");
      await page.screenshot({path: screenshot});
      await testInfo.attach("goal-hover", {path: screenshot, contentType: "image/png"});
      // The pointer can move onto the panel and scroll the whole goal; leaving both closes it, and Escape closes it too.
      await panel.hover();
      await expect(panel).toBeVisible();
      expect(await panel.evaluate(node => node.scrollHeight > node.clientHeight)).toBe(true);
      await page.mouse.wheel(0, 2_000);
      await expect.poll(() => panel.evaluate(node => Math.ceil(node.scrollTop + node.clientHeight) >= node.scrollHeight)).toBe(true);
      await expect(panel).toBeVisible();
      await expect(panel.getByText("Updated", {exact: false})).toBeInViewport();
      // A click inside (to select text) keeps it open.
      await panel.getByRole("heading", {name: "Done when · 6"}).click();
      await expect(panel).toBeVisible();
      await page.mouse.move(2, viewport.height - 2);
      await expect(panel).toBeHidden();
      await summary.focus();
      await page.keyboard.press("Shift+Tab");
      await page.keyboard.press("Tab");
      await expect(panel).toBeVisible();
      await panel.evaluate(node => { node.scrollTop = 0; });
      await page.keyboard.press("PageDown");
      await expect.poll(() => panel.evaluate(node => node.scrollTop)).toBeGreaterThan(0);
      await page.keyboard.press("Escape");
      await expect(panel).toBeHidden();
    } finally {
      await api.dispose();
    }
  }, [
    {name: "goal hover fixture Core", dispose: () => core ? stopCore(core) : Promise.resolve()},
    {name: "goal hover fixture model", dispose: () => new Promise<void>((resolve, reject) => {
      stub.server.close(error => error ? reject(error) : resolve());
      stub.server.closeAllConnections();
    })},
  ]);
});

test("Butler phone layout keeps the board, threads and an unsent question in reach on production LAN Core", async ({page, isMobile}, testInfo) => {
  test.skip(!isMobile, "Phone layout");
  test.setTimeout(240_000);
  const stub = await startModelStub(Promise.resolve(), Promise.resolve());
  let core: TestCore | undefined;
  await withOwnedCleanup(async () => {
    core = await startCore();
    const api = await playwrightRequest.newContext({baseURL: `${core.origin}/api/v1/`, extraHTTPHeaders: {Authorization: `Bearer ${core.token}`}});
    try {
      await waitForCoreApi(api, 90_000);
      await ignoreHostLoad(api);
      const create = async <T,>(route: string, data: object): Promise<T> => {
        const response = await coreMutation(api, "post", route, data);
        expect(response.ok(), await response.text()).toBe(true);
        return await response.json() as T;
      };
      const project = await create<{id: string}>("engagements", {name: "Phone layout fixture", status: "active", metadata: {}});
      const other = await create<{id: string}>("engagements", {name: "Second phone fixture", status: "active", metadata: {}});
      const provider = await create<{id: string; revision: number}>("providers", {name: "Phone layout model", provider_type: "vllm",
        endpoint: `${stub.origin}/v1`, enabled: true, is_local: true, model_allowlist: ["security-model"],
        privacy: {local_only: true, residency: [], permits_sensitive_data: false},
        metadata: {default_model: "security-model", options: {context_window: 32768}}});
      await create(`providers/${provider.id}/capabilities/verify`, {model: "security-model", expected_revision: provider.revision});
      const runtime = {backend: "provider", provider_id: provider.id, model: "security-model"};
      for (const engagement_id of [project.id, other.id]) await create("chat/control-assistant/session", {...runtime, engagement_id});
      const titles = ["Review release notes", "Check the documentation examples for consistency with the draft", "Sort the feedback"];
      for (const [index, title] of titles.entries()) await create("chat/goal-conversations", {...runtime, engagement_id: index === 2 ? other.id : project.id,
        title, objective: title, completion_criteria: ["Record review feedback"], proposed_by_butler: true});

      await page.addInitScript(id => localStorage.setItem("nebula.engagement", id), project.id);
      await pairBrowser(page, core, "Phone layout LAN browser");
      await page.goto(`${core.origin}/butler?project=${project.id}`);
      const board = page.getByRole("region", {name: "Status board"});
      const shot = async (name: string) => { await testInfo.attach(name, {body: await page.screenshot({path: testInfo.outputPath(`${name}.png`)}), contentType: "image/png"}); };
      await expect(board.getByText(titles[0], {exact: true}).first()).toBeVisible({timeout: 30_000});
      await shot("board");
      await board.getByRole("checkbox", {name: `Select ${titles[0]}`, exact: true}).click();
      await shot("selection");
      await board.getByRole("button", {name: "Clear", exact: true}).click();
      await startThread(page, PROMPTS.quick);
      await expect(page.getByRole("log", {name: "Butler thread messages"})).toContainText(ANSWERS.quick, {timeout: 60_000});
      await shot("thread");
      await page.getByRole("button", {name: "Back to threads"}).click();
      await shot("threads");

      // An unsent question survives iOS reloading the page, without hiding the threads.
      const rail = page.getByRole("navigation", {name: "Butler threads"});
      const composer = page.getByRole("textbox", {name: "Message Butler"});
      expect((await rail.boundingBox())!.height).toBeGreaterThan(300);
      await composer.fill("Which review");
      await composer.press("Enter");
      await composer.pressSequentially("comes first?");
      await expect(composer).toHaveValue("Which review\ncomes first?");
      await page.reload();
      await expect(composer).toHaveValue("Which review\ncomes first?", {timeout: 30_000});
      await expect(rail).toBeVisible();

      // The keyboard takes the lower half: the page fits above it and the tabs step aside.
      const tabs = page.getByRole("tablist", {name: "Butler mode"});
      await composer.focus();
      const keyboard = async (height: number | null) => page.evaluate(value => {
        const viewport = window.visualViewport!;
        if (value === null) delete (viewport as unknown as Record<string, unknown>).height;
        else Object.defineProperty(viewport, "height", {configurable: true, get: () => value});
        viewport.dispatchEvent(new Event("resize"));
      }, height);
      await keyboard(480);
      await expect(tabs).toBeHidden();
      const send = (await page.getByRole("button", {name: "Start thread"}).boundingBox())!;
      expect(send.y + send.height).toBeLessThanOrEqual(480);
      await shot("keyboard");
      await keyboard(null);
      await expect(tabs).toBeVisible();
      await composer.fill("");

      // Tabs sit at the bottom edge. A tapped count filters the board; tapping it again shows everything.
      const viewport = page.viewportSize()!;
      const bar = (await tabs.boundingBox())!;
      expect(Math.abs(bar.y + bar.height - viewport.height)).toBeLessThanOrEqual(1);
      const pulse = page.getByRole("group", {name: "Goal chat status across projects"});
      await pulse.getByRole("button", {name: "0 working"}).click();
      await expect(board.getByText("No goal chats are working right now.")).toBeVisible();
      await pulse.getByRole("button", {name: "3 need you"}).click();
      await expect(board.getByRole("status").filter({hasText: "Showing 3 goal chats that need you"})).toBeVisible();
      await openBoardTools(page);
      await expect(board.getByRole("button", {name: "Resume all idle"})).toHaveCount(0);
      await board.getByRole("button", {name: "Show all"}).click();
      await expect(board.getByRole("button", {name: "Resume all idle"})).toBeVisible();
      await page.getByRole("button", {name: "Board tools"}).click();

      // One row of selection actions until More actions opens the rest.
      await board.getByRole("checkbox", {name: `Select ${titles[0]}`, exact: true}).check();
      const selection = board.getByRole("region", {name: "Selected goal chats"});
      expect((await selection.boundingBox())!.height).toBeLessThanOrEqual(64);
      await openSelectionActions(page);
      await expect(selection.getByRole("button", {name: "Archive 1"})).toBeVisible();
      await selection.getByRole("button", {name: "Clear", exact: true}).click();

      // Previous and Next walk the board's goal chats without going back.
      await board.getByRole("article").first().getByRole("button").first().click();
      const brief = page.getByRole("region", {name: "Chat brief"});
      await expect(brief.getByText("1 of 3")).toBeVisible();
      await expect(brief.getByRole("button", {name: "Previous chat"})).toBeDisabled();
      await brief.getByRole("button", {name: "Next chat"}).click();
      await expect(brief.getByText("2 of 3")).toBeVisible();
      await shot("brief");
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
      for (const button of [...await tabs.getByRole("tab").all(), brief.getByRole("button", {name: "Next chat"})]) {
        expect((await button.boundingBox())!.height).toBeGreaterThanOrEqual(44);
      }
      expect((await new AxeBuilder({page}).include('[data-selection-recipient="butler"]').analyze()).violations).toEqual([]);
    } finally {
      await api.dispose();
    }
  }, [
    {name: "phone layout fixture Core", dispose: () => core ? stopCore(core) : Promise.resolve()},
    {name: "phone layout fixture model", dispose: () => stopModelStub(stub)},
  ]);
});
