import { describe, expect, it } from "vitest";
import type { ButlerThread } from "../api/butlerBoard";
import type { ChatAssistantConfig, HarnessProfile, ProviderHealth } from "../api/types";
import { askAboutTarget, askTraySummary, butlerRailOrder, butlerSideChatTabs, parseButlerExcerpts, butlerTitleSeed, withButlerExcerpts, butlerQuestionAbout, butlerQuestionAboutGoals, parseButlerQuestion, butlerThreadRequest, butlerThreadReservation, butlerThreadRuntime, butlerThreadTitle, filterBoardItems, filterProjectPicker, projectPickerGroups } from "./butlerThreads";

const config: ChatAssistantConfig = {
  backend: "provider",
  profileId: "cloud",
  model: "model-a",
  reasoningEffort: "high",
  mcpServerIds: ["mcp-1"],
  hookIds: [],
  includeKnowledge: true,
  allowCloudKnowledge: false,
  toolsEnabled: true,
  planningEnabled: false,
  allowSubagents: true,
  allowAgentMessaging: false,
  maxActiveSubagents: 3,
};

const provider = (overrides: Partial<ProviderHealth>) => ({ id: "cloud", name: "Cloud", kind: "commercial", local: false, permitsSensitiveData: true, ...overrides }) as ProviderHealth;

describe("Butler mode threads", () => {
  it("reuses the project's saved Butler settings for a new thread", () => {
    const runtime = butlerThreadRuntime(config, [provider({})], []);
    expect(runtime).toEqual({ ok: true, config, allowCloudToolResults: true });
    if (!runtime.ok) return;
    expect(butlerThreadReservation("p1", runtime, "Which chats need me?")).toMatchObject({
      engagementId: "p1", backend: "provider", providerId: "cloud", harnessProfileId: undefined,
      model: "model-a", mcpServerIds: ["mcp-1"], thread: true, title: "Which chats need me?", allowCloudToolResults: true,
    });
    expect(butlerThreadRequest("p1", "thread-1", runtime, [], "Hello")).toMatchObject({
      controlAssistant: true, engagementId: "p1", sessionId: "thread-1", backend: "provider", providerId: "cloud",
      model: "model-a", reasoningEffort: "high", toolsEnabled: true, allowSubagents: true, maxActiveSubagents: 3,
      messages: [{ role: "user", content: "Hello" }], allowCloudToolResults: true,
    });
  });

  it("explains what to fix when Butler cannot run a thread", () => {
    expect(butlerThreadRuntime(undefined, [], [])).toMatchObject({ ok: false, error: expect.stringContaining("Open the Butler panel once") });
    expect(butlerThreadRuntime(config, [], [])).toMatchObject({ ok: false, error: expect.stringContaining("no longer available") });
    expect(butlerThreadRuntime(config, [provider({ permitsSensitiveData: false })], [])).toMatchObject({ ok: false, error: expect.stringContaining("text only") });
    expect(butlerThreadRuntime(config, [provider({ local: true, permitsSensitiveData: false })], [])).toMatchObject({ ok: true, allowCloudToolResults: false });
  });

  it("sends harness options only to a harness Butler", () => {
    const harness = { id: "codex", name: "Codex", localOnly: true, permitsSensitiveData: false, models: ["gpt"], modelOptions: [] } as unknown as HarnessProfile;
    const runtime = butlerThreadRuntime({ ...config, backend: "harness", profileId: "codex", model: "gpt", harnessReasoningEffort: "medium" }, [], [harness]);
    expect(runtime.ok).toBe(true);
    if (!runtime.ok) return;
    expect(butlerThreadReservation("p1", runtime, "t")).toMatchObject({ backend: "harness", providerId: undefined, harnessProfileId: "codex", harnessReasoningEffort: "medium" });
    expect(butlerThreadRequest("p1", "s", runtime, [harness], "x")).toMatchObject({ backend: "harness", harnessProfileId: "codex", reasoningEffort: undefined, harnessReasoningEffort: "medium" });
  });

  it("titles threads from the question and names the chat it asks about", () => {
    expect(butlerThreadTitle("  Which   chats\nneed me?  ")).toBe("Which chats need me?");
    expect(butlerThreadTitle("x".repeat(120))).toHaveLength(80);
    expect(butlerThreadTitle("   ")).toBe("Butler thread");
    const about = butlerQuestionAbout({ sessionId: "s9", title: "Kernel fuzz", now: "Approve run_command: make install", project: { id: "p", name: "R" }, section: "active", state: "waiting", backend: "provider", isSubagent: false, updatedAt: "" }, "Is this safe?");
    expect(about).toContain('About the chat "Kernel fuzz" (conversation s9 in this project). Current status: Approve run_command: make install.');
    expect(about.endsWith("Is this safe?")).toBe(true);
    expect(butlerQuestionAbout(undefined, "Plain")).toBe("Plain");
  });
});

describe("project thread picker", () => {
  it("puts projects with waiting or working chats first and leaves archived out", () => {
    const projects = [
      { id: "quiet", name: "Quiet", status: "active" },
      { id: "busy", name: "Busy", status: "active" },
      { id: "needs", name: "Needs you", status: "active" },
      { id: "old", name: "Old", status: "archived" },
    ];
    const items = [
      { state: "working", project: { id: "busy", name: "Busy" } },
      { state: "working", project: { id: "busy", name: "Busy" } },
      { state: "working", project: { id: "needs", name: "Needs you" } },
      { state: "waiting", project: { id: "needs", name: "Needs you" } },
      { state: "working", project: { id: "old", name: "Old" } },
    ] as Parameters<typeof projectPickerGroups>[1];
    const groups = projectPickerGroups(projects, items);
    expect(groups.active.map(({ project, label }) => [project.id, label])).toEqual([
      ["busy", "2 working"],
      ["needs", "1 need you"],
    ]);
    expect(groups.quiet.map((project) => project.id)).toEqual(["quiet"]);
  });
});

describe("Butler mode search", () => {
  const groups = {
    active: [{ project: { id: "bb", name: "Apple Bug Bounty" }, label: "14 working" }, { project: { id: "sim", name: "Sim Lab" }, label: "2 need you" }],
    quiet: [{ id: "tv", name: "Apple TV fuzzing" }, { id: "notes", name: "Notes" }],
  };

  it("filters the project picker on every word of the name, Active before Quiet", () => {
    expect(filterProjectPicker(groups, "").options.map((option) => [option.project.id, option.group, option.label])).toEqual([
      ["bb", "active", "14 working"], ["sim", "active", "2 need you"], ["tv", "quiet", undefined], ["notes", "quiet", undefined],
    ]);
    expect(filterProjectPicker(groups, "  APPLE ").options.map((option) => option.project.id)).toEqual(["bb", "tv"]);
    expect(filterProjectPicker(groups, "apple fuzz").options.map((option) => option.project.id)).toEqual(["tv"]);
    expect(filterProjectPicker(groups, "missing")).toEqual({ options: [], total: 0 });
  });

  it("renders only the first rows of a long project list and counts the rest", () => {
    const many = { active: [], quiet: Array.from({ length: 1000 }, (_, index) => ({ id: `p${index}`, name: `Project ${index}` })) };
    const result = filterProjectPicker(many, "project");
    expect(result.options).toHaveLength(80);
    expect(result.total).toBe(1000);
    expect(filterProjectPicker(many, "project 999").options.map((option) => option.project.id)).toEqual(["p999"]);
  });

  it("filters board cards by chat title, project name or model", () => {
    const items = [
      { title: "Run exact-build simulation", project: { id: "bb", name: "Apple Bug Bounty" }, model: "deepseek/deepseek-v4.1-flash" },
      { title: "Complete the Recon review", project: { id: "bb", name: "Apple Bug Bounty" }, model: "gpt-5" },
      { title: "Triage crashes", project: { id: "sim", name: "Sim Lab" } },
    ];
    expect(filterBoardItems(items, "")).toEqual(items);
    expect(filterBoardItems(items, "bug bounty").map((item) => item.title)).toEqual(["Run exact-build simulation", "Complete the Recon review"]);
    expect(filterBoardItems(items, "recon bounty").map((item) => item.title)).toEqual(["Complete the Recon review"]);
    expect(filterBoardItems(items, "DEEPSEEK").map((item) => item.title)).toEqual(["Run exact-build simulation"]);
    expect(filterBoardItems(items, "sim lab crash").map((item) => item.title)).toEqual(["Triage crashes"]);
    expect(filterBoardItems(items, "nothing")).toEqual([]);
  });

  it("searches goal chats in every section alike", () => {
    const items = [
      { title: "Fuzz parser", project: { id: "bb", name: "Bounty" }, section: "active" as const },
      { title: "Paused fuzz", project: { id: "bb", name: "Bounty" }, section: "idle" as const },
      { title: "Old fuzz run", project: { id: "r", name: "Research" }, section: "completed" as const },
    ];
    expect(filterBoardItems(items, "fuzz").map((item) => item.section)).toEqual(["active", "idle", "completed"]);
    expect(filterBoardItems(items, "research fuzz").map((item) => item.title)).toEqual(["Old fuzz run"]);
  });
});

describe("askAboutTarget", () => {
  const research = { project: { id: "research", name: "Research" } };
  it("quotes into the open thread when it works in the chat's project, even while it answers", () => {
    expect(askAboutTarget(research, research)).toBe("reply");
  });
  it("starts a new thread when no thread is open or it works in another project", () => {
    expect(askAboutTarget(undefined, research)).toBe("new");
    expect(askAboutTarget({ project: { id: "other", name: "Other" } }, research)).toBe("new");
  });
});

describe("questions about several goals", () => {
  const goal = (sessionId: string, title: string, now?: string) => ({ sessionId, title, now });

  it("lists every chat, asks for one section each, and names the sibling threads", () => {
    const content = butlerQuestionAboutGoals([goal("s1", "Run build", "Working"), goal("s2", "Docs\nbuild")], "Which is closer?", [{ projectName: "Research", threadId: "t9" }]);
    expect(content).toBe('About these chats in this project:\n- "Run build" (conversation s1). Current status: Working.\n- "Docs build" (conversation s2).\nAnswer with one section per chat, headed by its title.\nAsked together with Butler threads in other projects: Research (thread t9).\n\nWhich is closer?');
    expect(parseButlerQuestion(content)).toEqual({ goals: [{ sessionId: "s1", title: "Run build" }, { sessionId: "s2", title: "Docs build" }], siblings: [{ projectName: "Research", threadId: "t9" }], prompt: "Which is closer?" });
  });

  it("keeps the single-chat form for one goal and reads it back", () => {
    const content = butlerQuestionAboutGoals([goal("s1", "Run build")], "Why?");
    expect(content).toBe(butlerQuestionAbout({ sessionId: "s1", title: "Run build" }, "Why?"));
    expect(parseButlerQuestion(content)).toEqual({ goals: [{ sessionId: "s1", title: "Run build" }], siblings: [], prompt: "Why?" });
    expect(parseButlerQuestion("Plain question")).toEqual({ goals: [], siblings: [], prompt: "Plain question" });
  });

  it("summarizes the tray by project in the order goals were added", () => {
    const a = { id: "a", name: "Docs" };
    const r = { id: "r", name: "Research" };
    expect(askTraySummary([{ project: a }, { project: r }, { project: a }])).toBe("Docs (2 goals), Research (1 goal)");
  });
});

describe("Butler side chats", () => {
  const thread = (sessionId: string, extra: Partial<ButlerThread> = {}): ButlerThread => ({ sessionId, title: sessionId, project: { id: "p", name: "P" }, state: "idle", updatedAt: "2026-12-19T10:00:00Z", ...extra });
  // Newest activity first, as Core lists them.
  const threads = [
    thread("side-2", { sideOf: "main", createdAt: "2026-12-19T09:02:00Z" }),
    thread("other"),
    thread("main", { createdAt: "2026-12-19T08:00:00Z" }),
    thread("side-1", { sideOf: "main", createdAt: "2026-12-19T09:01:00Z" }),
    thread("orphan", { sideOf: "archived-thread" }),
  ];
  it("lists side chats under their thread in the order they started", () => {
    expect(butlerRailOrder(threads).map(({ thread: item, side }) => `${item.sessionId}${side ? " (side)" : ""}`)).toEqual([
      "other", "main", "side-1 (side)", "side-2 (side)", "orphan",
    ]);
  });
  it("shows the thread and its side chats as tabs from any of them", () => {
    expect(butlerSideChatTabs(threads, "side-2").map((item) => item.sessionId)).toEqual(["main", "side-1", "side-2"]);
    expect(butlerSideChatTabs(threads, "main").map((item) => item.sessionId)).toEqual(["main", "side-1", "side-2"]);
    expect(butlerSideChatTabs(threads, "other")).toEqual([]);
  });
});

describe("excerpts with notes", () => {
  it("sends each excerpt with its note and reads them back from the saved message", () => {
    const content = withButlerExcerpts("Why the gap?", [
      { label: "Side chat: Race", text: "412 ms\nafter spawn", note: "compare with\n90 ms" },
      { label: "Butler thread: Stall", text: "plain", truncated: true },
    ]);
    expect(content).toBe('Context from Side chat: Race:\n"""\n412 ms\nafter spawn\n"""\nOperator\'s note on this excerpt: compare with 90 ms\n\nContext from Butler thread: Stall (shortened):\n"""\nplain\n"""\n\nWhy the gap?');
    expect(parseButlerExcerpts(content)).toEqual({
      excerpts: [
        { label: "Side chat: Race", text: "412 ms\nafter spawn", note: "compare with 90 ms", truncated: undefined },
        { label: "Butler thread: Stall", text: "plain", truncated: true, note: undefined },
      ],
      prompt: "Why the gap?",
    });
    expect(parseButlerExcerpts("No excerpts here")).toEqual({ excerpts: [], prompt: "No excerpts here" });
  });
  it("sends noted excerpts on their own, and names the thread from the first note", () => {
    const excerpts = [{ label: "Butler thread: Host", text: "went offline again", note: "this host is already on" }];
    const content = withButlerExcerpts("", excerpts);
    expect(content).toBe('Context from Butler thread: Host:\n"""\nwent offline again\n"""\nOperator\'s note on this excerpt: this host is already on');
    expect(parseButlerExcerpts(content)).toEqual({ excerpts: [{ ...excerpts[0], truncated: undefined }], prompt: "" });
    // Core may keep or drop a trailing newline.
    expect(parseButlerExcerpts(`${content}\n`).excerpts).toHaveLength(1);
    expect(butlerTitleSeed("", excerpts)).toBe("this host is already on");
    expect(butlerTitleSeed("", [{ text: "went offline again" }])).toBe("went offline again");
    expect(butlerTitleSeed("Why?", excerpts)).toBe("Why?");
  });
});
