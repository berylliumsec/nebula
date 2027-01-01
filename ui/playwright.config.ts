import {parallelCoreSpecs} from "../scripts/playwright_entry_args.mjs";
import conversationOrder from "./playwright.conversation-order.config";
import applicationModel from "./playwright.application-model.config";
import applicationReopen from "./playwright.application-reopen.config";
import hostMode from "./playwright.host-mode.config";
import projectDeletion from "./playwright.project-deletion.config";
import workspaceQuota from "./playwright.workspace-quota.config";
import workspaceRecovery from "./playwright.workspace-recovery.config";
import workspaceEditor from "./playwright.workspace-editor.config";
import reconnection from "./playwright.reconnection.config";
import thinking from "./playwright.thinking.config";
import hostLoad from "./playwright.host-load.config";
import hostCpuBudget from "./playwright.host-cpu-budget.config";
import memoryBudgets from "./playwright.memory-budgets.config";
import runtimeContinuity from "./playwright.runtime-continuity.config";
import universalAgents from "./playwright.universal-agents.config";
import { defineConfig, devices } from "@playwright/test";
import { assertPlaywrightInvocation } from "../scripts/test_scope_guard.mjs";

// Protect direct npx invocations as well as guarded npm scripts.
assertPlaywrightInvocation(process.argv.slice(2));

const testPort = process.env.NEBULA_UI_TEST_PORT ?? "1420";
const testHost = process.env.NEBULA_UI_TEST_HOST ?? "127.0.0.1";
const testCommand = process.env.NEBULA_UI_TEST_COMMAND
  ?? `npm run dev -- --host ${testHost} --port ${testPort}`;
// Selecting real-Core must never implicitly schedule unrelated browser projects.
const isolatedMatrixEntry = true;
const coreSpecPatterns = ["**/real-core.spec.ts", ...parallelCoreSpecs.map(file => `**/${file.slice("tests/".length)}`)];

// Workers inherit the validated parent selection rather than its CLI arguments.
const selectedArgs: string[] = JSON.parse(process.env.NEBULA_PLAYWRIGHT_FOCUSED_ARGS ?? "[]");
// One invocation owns one fixture server; reject incompatible selections early.
const fixtureConfigs = {
  "tests/conversation-order.spec.ts": conversationOrder,
  "tests/assistant-browser-viewer.spec.ts": applicationModel,
  "tests/working-knowledge.spec.ts": applicationModel,
  "tests/application-reopen.spec.ts": applicationReopen,
  "tests/host-mode.spec.ts": hostMode,
  "tests/project-deletion.spec.ts": projectDeletion,
  "tests/workspace-quota.spec.ts": workspaceQuota,
  "tests/workspace-recovery.spec.ts": workspaceRecovery,
  "tests/workspace-editor.spec.ts": workspaceEditor,
  "tests/chat-reconnection.spec.ts": reconnection,
  "tests/thinking.spec.ts": thinking,
  "tests/host-load.spec.ts": hostLoad,
  "tests/host-cpu-budget.spec.ts": hostCpuBudget,
  "tests/memory-budgets.spec.ts": memoryBudgets,
  "tests/runtime-continuity.spec.ts": runtimeContinuity,
  "tests/universal-agents.spec.ts": universalAgents,
};
const selectedFiles = selectedArgs.filter(arg => /^tests\/.*\.spec\.tsx?$/.test(arg));
const selectedFixtures = selectedFiles.map(file => fixtureConfigs[file as keyof typeof fixtureConfigs]);
if (selectedFixtures.some(Boolean) && new Set(selectedFixtures).size > 1) {
  throw new Error("Select one fixture configuration per Playwright invocation.");
}
export default selectedFixtures.find(Boolean) ?? defineConfig({
  testDir: "./tests",
  // Usage-video scripts mutate a narrated fixture and have their own config.
  // They are not product acceptance tests and must not enter deployment E2E.
  testIgnore: "**/usage/**",
  fullyParallel: false,
  forbidOnly: Boolean(process.env.CI),
  retries: process.env.NEBULA_RELEASE_CORE_SMOKE === "1" ? 0 : process.env.CI ? 2 : 0,
  reporter: process.env.CI ? [["github"], ["json", {outputFile: "test-results/results.json"}]] : "list",
  expect: {
    toHaveScreenshot: {
      animations: "disabled",
      caret: "hide",
      maxDiffPixelRatio: 0.015,
    },
  },
  use: {
    baseURL: `http://${testHost}:${testPort}`,
    colorScheme: "dark",
    reducedMotion: "reduce",
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
  },
  projects: [
    ...[
      {name: "assistant-real-desktop", use: {...devices["Desktop Chrome"], viewport: {width: 1440, height: 900}}},
      {name: "assistant-real-compact", use: {...devices["Desktop Chrome"], viewport: {width: 1024, height: 768}}},
      ...[320, 390, 430].flatMap(width => [
        {name: `assistant-real-chromium-${width}`, use: {...devices["Pixel 5"], viewport: {width, height: 844}}},
        {name: `assistant-real-webkit-${width}`, use: {...devices["iPhone 13"], viewport: {width, height: 844}}},
      ]),
    ].map(project => ({...project, testMatch: [...coreSpecPatterns, "**/work-import.spec.ts", "**/mcp-project-scope.spec.ts", "**/butler-notes.spec.ts", "**/butler-subagents.spec.ts", "**/butler-queue.spec.ts", "**/butler-mode.spec.ts", "**/butler-checkins.spec.ts", "**/butler-goal-models.spec.ts", "**/ios-shell-real-core.spec.ts"], grep: /Settings loads sections on demand|Butler side chats|Butler phone layout|Butler goal card hover|Butler reply typography|Butler goal brief preserves|Butler stage notes|Butler check-ins|Butler goal models|Butler independent reviewers|Butler bulk runtime|Butler coordinates selected goals|Butler asks about all active goals across projects|Butler edits a previous message|browser harness|assistant upgrade|assistant planning|project removal|project execution mode|Butler project lifecycle|mcp import|project MCP catalog|ssh environments|work hub|runtime usage|notebook real Core|mission toolbar/})),
    ...[
      { name: "browser-chromium-landscape", device: "Pixel 5" },
      { name: "browser-webkit-landscape", device: "iPhone 13" },
    ].map(({ name, device }) => ({
      name, testMatch: "**/interface.spec.ts", grep: /browser Assistant |universal search opens within the viewport/,
      use: { ...devices[device], viewport: { width: 844, height: 390 } },
    })),
    {
      name: "desktop",
      testIgnore: [...coreSpecPatterns, "**/ios-shell-real-core.spec.ts", "**/usage/**"],
      use: { ...devices["Desktop Chrome"], viewport: { width: 1440, height: 900 } },
    },
    {
      name: "compact",
      testIgnore: [...coreSpecPatterns, "**/ios-shell-real-core.spec.ts", "**/usage/**"],
      use: { ...devices["Desktop Chrome"], viewport: { width: 1024, height: 700 } },
    },
    {
      name: "narrow",
      testIgnore: [...coreSpecPatterns, "**/ios-shell-real-core.spec.ts", "**/usage/**"],
      use: { ...devices["Desktop Chrome"], viewport: { width: 390, height: 844 } },
    },
    {
      name: "mobile-chromium",
      testMatch: ["**/interface.spec.ts", "**/work-block.spec.ts"],
      grep: /work block |provider options explain the working ceiling|OpenRouter profile policy offers ZDR and allowed upstreams|knowledge model banner|working context panel|phone shell |tool suggestions |assistant popup|stabilization Nebula Voice|assistant settings expose provider metadata|Terminal opens Assistant beside the live shell|Assistant opens the live terminal beside the chat|browser Assistant |assistant upgrade|universal search opens|VPN settings keep|theme picker|host folder picker|project scope normalizes|mission workflow|mission result actions|completed harness output|activity ledger groups repeated work|assistant follow-up queue|assistant live guidance|assistant context pack|conversation switching|harness model controls|AI writing submits the visible supported model|New chat detaches|oversized harness activity|audit every primary workspace view|audit primary mutation dialogs|paired-device settings|mobile Workbench navigation|browser research tools expose durable workflows|product typography and touch contracts|shared actions keep sleek geometry|terminal screenshot capture|terminal VPN boundary|code editor keeps its caret|terminal and notes keep a visible focused caret|Zero keeps one navigable panoramic shell|editing a sent message|Phosphor icon pack|chat companions reveal Code, Browser, and Notes from the conversation|notebook Workbench tab and chat companion keep the same Python file/,

      use: { ...devices["Pixel 5"] },
    },
    {
      name: "mobile-chromium-ledger-390",
      testMatch: "**/interface.spec.ts",
      grep: /phone shell Settings descriptions|universal search opens within the viewport|assistant popup|stabilization Nebula Voice|Terminal opens Assistant beside the live shell|Assistant opens the live terminal beside the chat|browser Assistant |assistant upgrade|activity ledger groups repeated work|assistant follow-up queue|conversation switching|Phosphor icon pack|chat companions reveal Code, Browser, and Notes from the conversation|notebook Workbench tab and chat companion keep the same Python file/,

      use: { ...devices["Pixel 5"], viewport: { width: 390, height: 844 } },
    },
    {
      name: "mobile-chromium-small",
      testMatch: "**/interface.spec.ts",
      grep: /GUI parity |phone shell |advanced session binding|assistant popup|stabilization Nebula Voice|Terminal opens Assistant beside the live shell|Assistant opens the live terminal beside the chat|browser Assistant |assistant upgrade|universal search opens|VPN settings keep|theme picker|host folder picker|project scope normalizes|mission workflow|mission result actions|completed harness output|activity ledger groups repeated work|assistant follow-up queue|assistant live guidance|assistant context pack|conversation switching|harness model controls|AI writing submits the visible supported model|New chat detaches|oversized harness activity|audit every primary workspace view|audit primary mutation dialogs|paired-device settings|mobile Workbench navigation|browser research tools expose durable workflows|product typography and touch contracts|shared actions keep sleek geometry|terminal screenshot capture|terminal VPN boundary|code editor keeps its caret|terminal and notes keep a visible focused caret|Zero keeps one navigable panoramic shell|editing a sent message|Phosphor icon pack|chat companions reveal Code, Browser, and Notes from the conversation|notebook Workbench tab and chat companion keep the same Python file/,

      use: { ...devices["Pixel 5"], viewport: { width: 320, height: 700 } },
    },
    {
      name: "mobile-chromium-wide",
      testMatch: "**/interface.spec.ts",
      grep: /phone shell |assistant popup|stabilization Nebula Voice|Terminal opens Assistant beside the live shell|Assistant opens the live terminal beside the chat|browser Assistant |assistant upgrade|universal search opens|VPN settings keep|theme picker|host folder picker|mission result actions|activity ledger groups repeated work|assistant follow-up queue|browser research tools expose durable workflows|completed harness output|terminal VPN boundary|conversation switching|Phosphor icon pack|chat companions reveal Code, Browser, and Notes from the conversation|notebook Workbench tab and chat companion keep the same Python file/,

      use: { ...devices["Pixel 5"], viewport: { width: 430, height: 932 } },
    },
    {
      name: "mobile-webkit-small",
      testMatch: "**/interface.spec.ts",
      grep: /phone shell |advanced session binding|assistant popup|stabilization Nebula Voice|Terminal opens Assistant beside the live shell|Assistant opens the live terminal beside the chat|browser Assistant |assistant upgrade|universal search opens|VPN settings keep|theme picker|host folder picker|mission result actions|activity ledger groups repeated work|assistant follow-up queue|browser research tools expose durable workflows|completed harness output|terminal VPN boundary|conversation switching|Phosphor icon pack|chat companions reveal Code, Browser, and Notes from the conversation|notebook Workbench tab and chat companion keep the same Python file/,

      use: { ...devices["iPhone 13"], viewport: { width: 320, height: 700 } },
    },
    {
      name: "mobile-webkit",
      testMatch: ["**/interface.spec.ts", "**/work-block.spec.ts"],
      grep: /work block |GUI parity |provider options explain the working ceiling|OpenRouter profile policy offers ZDR and allowed upstreams|knowledge model banner|working context panel|phone shell |tool suggestions |assistant popup|stabilization Nebula Voice|assistant settings expose provider metadata|Terminal opens Assistant beside the live shell|Assistant opens the live terminal beside the chat|browser Assistant |assistant upgrade|universal search opens|VPN settings keep|theme picker|host folder picker|project scope normalizes|mission workflow|mission result actions|completed harness output|activity ledger groups repeated work|assistant follow-up queue|assistant live guidance|assistant context pack|conversation switching|harness model controls|AI writing submits the visible supported model|New chat detaches|oversized harness activity|audit every primary workspace view|audit primary mutation dialogs|paired-device settings|mobile Workbench navigation|browser research tools expose durable workflows|product typography and touch contracts|shared actions keep sleek geometry|terminal screenshot capture|terminal VPN boundary|code editor keeps its caret|terminal and notes keep a visible focused caret|Zero keeps one navigable panoramic shell|Phosphor icon pack|chat companions reveal Code, Browser, and Notes from the conversation|notebook Workbench tab and chat companion keep the same Python file/,

      use: { ...devices["iPhone 13"] },
    },
    {
      name: "mobile-webkit-wide",
      testMatch: "**/interface.spec.ts",
      grep: /phone shell |assistant popup|stabilization Nebula Voice|Terminal opens Assistant beside the live shell|Assistant opens the live terminal beside the chat|browser Assistant |assistant upgrade|universal search opens|VPN settings keep|theme picker|host folder picker|project scope normalizes|mission workflow|mission result actions|completed harness output|activity ledger groups repeated work|assistant follow-up queue|assistant context pack|conversation switching|harness model controls|AI writing submits the visible supported model|New chat detaches|oversized harness activity|audit every primary workspace view|audit primary mutation dialogs|paired-device settings|mobile Workbench navigation|browser research tools expose durable workflows|product typography and touch contracts|shared actions keep sleek geometry|terminal screenshot capture|terminal VPN boundary|code editor keeps its caret|terminal and notes keep a visible focused caret|Zero keeps one navigable panoramic shell|Phosphor icon pack|chat companions reveal Code, Browser, and Notes from the conversation|notebook Workbench tab and chat companion keep the same Python file/,

      use: { ...devices["iPhone 13"], viewport: { width: 430, height: 932 } },
    },
    // Work board geometry in desktop WebKit; the assistant-real projects cover Chromium and phone WebKit.
    {
      name: "assistant-real-webkit-desktop", testMatch: "**/work-import.spec.ts", grep: /work hub board layout /,
      use: { ...devices["Desktop Safari"], viewport: { width: 1440, height: 900 } },
    },
    {
      name: "real-core",
      testMatch: coreSpecPatterns,
      // The release case is maintained in its dedicated spec.
      grepInvert: /real-core\.spec\.ts.*release core smoke pairs, creates a project, and retains one answer/,
      dependencies: isolatedMatrixEntry ? [] : ["desktop", "compact", "narrow"],
      // Each case starts its own Core; work sent early waits for the project worker.
      expect: { timeout: 20_000 },
      use: {
        ...devices["Desktop Chrome"],
        viewport: { width: 1440, height: 900 },
        // The release DEB bundles full Chromium and deliberately omits its headless shell.
        ...(process.env.NEBULA_RELEASE_CORE_SMOKE === "1" ? { channel: "chromium" } : {}),
      },
    },
  ].map(project => ({
    ...project,
    // Stabilization journeys must not silently disappear behind older per-screen
    // filters. File/project boundaries still apply, including isolated real Core.
    ...("grep" in project ? {grep: new RegExp(`stabilization|automation callback|iPhone assistant shell|${project.name.startsWith("mobile-") ? "provider and harness usage|" : ""}${project.grep.source}`)} : {}),
  })),
  // Focused Core journeys serve their own production UI and never use Vite.
  webServer: process.env.NEBULA_RELEASE_CORE_SMOKE === "1" || (selectedFiles.length > 0 && selectedFiles.every(file => parallelCoreSpecs.includes(file))) ? undefined : {
    command: testCommand,
    url: `http://${testHost}:${testPort}`,
    reuseExistingServer: !process.env.CI,
    timeout: 120_000,
  },
});
