import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { AssistantMarkdown } from "./AssistantMarkdown";
import { parseExactFences } from "./assistantCode";

describe("exact assistant Markdown", () => {
  it("keeps streamed text visible and only enables exact code actions after completion", async () => {
    const onRun = vi.fn();
    const code = "```sh\nprintf 'ready\\n'\n```";
    const view = render(<AssistantMarkdown content={code.slice(0, 12)} streaming durable={false} messageId="stream" runnableLanguages={new Set(["sh"])} onRun={onRun} />);
    view.rerender(<AssistantMarkdown content={code} streaming durable={false} messageId="stream" runnableLanguages={new Set(["sh"])} onRun={onRun} />);
    await waitFor(() => expect(screen.getByText(/ready/)).toBeVisible());
    expect(screen.queryByRole("button", {name: /run/i})).not.toBeInTheDocument();
    view.rerender(<AssistantMarkdown content={code} durable messageId="stream" runnableLanguages={new Set(["sh"])} onRun={onRun} />);
    expect(screen.getByRole("button", {name: /Review and run sh code/})).toBeEnabled();
  });
  it("shows failed copying beside the control and permits a successful retry on LAN", async () => {
    const user = userEvent.setup();
    const originalClipboard = navigator.clipboard;
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: undefined });
    const copy = vi.fn().mockReturnValueOnce(false).mockReturnValueOnce(true);
    Object.defineProperty(document, "execCommand", { configurable: true, value: copy });
    render(<AssistantMarkdown content={"```python\nprint('ok')\n```"} durable messageId="copy-retry" runnableLanguages={new Set()} onRun={vi.fn()} />);
    await user.click(screen.getByRole("button", { name: "Copy exact code" }));
    expect(screen.getByRole("status")).toHaveTextContent("Copy failed. Select the text and copy it manually, or try again.");
    expect(screen.getByRole("status")).not.toHaveClass("sr-only");
    await user.click(screen.getByRole("button", { name: "Copy exact code" }));
    expect(screen.getByRole("status")).toHaveTextContent("Copied exact source");
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: originalClipboard });
  });
  it("retains exact closed fence offsets and makes an unclosed fence inert", () => {
    const exact = "before\r\n```python meta\r\n\tprint('λ')\r\n```\r\nafter";
    const parsed = parseExactFences(exact);
    expect(parsed.unmatchedStart).toBeUndefined();
    expect(parsed.blocks[0].source).toBe("\tprint('λ')\r\n");
    expect(exact.slice(parsed.blocks[0].sourceStart, parsed.blocks[0].sourceEnd)).toBe(parsed.blocks[0].source);

    const malformed = parseExactFences("ok\n```sh\necho no close\n");
    expect(malformed.blocks).toEqual([]);
    expect(malformed.unmatchedStart).toBe(3);
  });

  it("names read-only task-list boxes by their state", () => {
    render(<AssistantMarkdown content={"- [x] Sweep 10.20.0.0/24\n- [ ] Ask whether .40 is in scope"} durable={false} runnableLanguages={new Set()} onRun={vi.fn()} />);
    const done = screen.getByRole("checkbox", { name: "Done" });
    const todo = screen.getByRole("checkbox", { name: "To do" });
    expect(done).toBeChecked();
    expect(done).toBeDisabled();
    expect(todo).not.toBeChecked();
    expect(todo).toBeDisabled();
  });

  it("blocks raw HTML, images, and unsafe link protocols", () => {
    const onRun = vi.fn();
    const { container } = render(
      <AssistantMarkdown
        content={'<img src=x onerror="alert(1)">\n\n![remote](https://example.test/pixel.png)\n\n[unsafe](javascript:alert(1)) [safe](https://example.test/)'}
        durable
        messageId="message-1"
        runnableLanguages={new Set(["python"])}
        onRun={onRun}
      />,
    );
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("script")).toBeNull();
    expect(screen.getByText("unsafe").closest("a")).not.toHaveAttribute("href");
    expect(screen.getByRole("link", { name: "safe" })).toHaveAttribute("href", "https://example.test/");
  });

  it("opens workspace files in Code and web links in Browser", async () => {
    const user = userEvent.setup();
    const onOpenFile = vi.fn();
    const onOpenWebLink = vi.fn();
    const external = vi.spyOn(globalThis, "open").mockImplementation(() => null);
    render(<AssistantMarkdown content="[file](/home/agent/nebula/ui/src/App.tsx#L42) [web](https://example.test/) [outside](/tmp/secret)" durable runnableLanguages={new Set()} onRun={vi.fn()} workspacePath="/home/agent/nebula" onOpenFile={onOpenFile} onOpenWebLink={onOpenWebLink} />);
    await user.click(screen.getByRole("link", { name: "file" }));
    await user.click(screen.getByRole("link", { name: "web" }));
    expect(onOpenFile).toHaveBeenCalledWith({ path: "ui/src/App.tsx", line: 42 });
    expect(onOpenWebLink).toHaveBeenCalledWith("https://example.test/");
    expect(screen.getByText("outside").closest("a")).not.toHaveAttribute("href");
    expect(external).not.toHaveBeenCalled();
    external.mockRestore();
  });

  it("copies and runs only immutable selected source with UTF-8 byte offsets", async () => {
    const user = userEvent.setup();
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    const onRun = vi.fn();
    const source = "aλb\n";
    const { container } = render(
      <AssistantMarkdown
        content={`\`\`\`python\n${source}\`\`\`\n`}
        durable
        messageId="message-1"
        runnableLanguages={new Set(["python"])}
        onRun={onRun}
      />,
    );
    const code = container.querySelector(".assistant-code-block code");
    expect(code?.textContent).toBe(source);
    const walker = document.createTreeWalker(code as Node, NodeFilter.SHOW_TEXT);
    let lambdaNode: Text | undefined;
    while (walker.nextNode()) {
      const node = walker.currentNode as Text;
      if (node.data.includes("λ")) { lambdaNode = node; break; }
    }
    expect(lambdaNode).toBeDefined();
    const offset = lambdaNode?.data.indexOf("λ") ?? 0;
    const range = document.createRange();
    range.setStart(lambdaNode as Text, offset);
    range.setEnd(lambdaNode as Text, offset + 1);
    const selection = globalThis.getSelection();
    selection?.removeAllRanges();
    selection?.addRange(range);

    const block = container.querySelector(".assistant-code-block") as HTMLElement;
    await user.click(within(block).getByRole("button", { name: "Copy exact code" }));
    expect(writeText).toHaveBeenCalledWith("λ");
    await user.click(within(block).getByRole("button", { name: "Review and run python code" }));
    await waitFor(() => expect(onRun).toHaveBeenCalledTimes(1));
    expect(onRun.mock.calls[0][0]).toMatchObject({
      source: "λ",
      language: "python",
      origin: {
        messageId: "message-1",
        selectionStartByte: 1,
        selectionEndByte: 3,
      },
    });
  });

  it("shows Copy but not Run for unsupported, unavailable, or non-durable fences", () => {
    const onRun = vi.fn();
    const { rerender } = render(
      <AssistantMarkdown content={'```json\n{"safe": true}\n```'} durable messageId="m" runnableLanguages={new Set(["python"])} onRun={onRun} />,
    );
    expect(screen.getByRole("button", { name: "Copy exact code" })).toBeVisible();
    expect(screen.queryByRole("button", { name: /Review and run/ })).toBeNull();
    rerender(<AssistantMarkdown content={'```python\nprint(1)\n```'} durable messageId="m" runnableLanguages={new Set()} onRun={onRun} />);
    expect(screen.queryByRole("button", { name: /Review and run/ })).toBeNull();
    rerender(<AssistantMarkdown content={'```python\nprint(1)\n```'} durable={false} messageId="m" runnableLanguages={new Set(["python"])} onRun={onRun} />);
    expect(screen.queryByRole("button", { name: /Review and run/ })).toBeNull();
  });

  it("renders unlabeled and labeled user code fences as separate exact blocks", () => {
    const { container } = render(
      <AssistantMarkdown
        content={"Before `inline`.\n\n```\n0x100002580: bl 0x100009a84\n```\n\n```json\n{\"path\": \"projects/research/artifacts/evidence/result.json\"}\n```"}
        durable={false}
        messageId="subagent-task"
        runnableLanguages={new Set(["python"])}
        onRun={vi.fn()}
      />,
    );
    const blocks = container.querySelectorAll(".assistant-code-block");
    expect(blocks).toHaveLength(2);
    expect(blocks[0].querySelector("code")?.textContent).toBe("0x100002580: bl 0x100009a84\n");
    expect(blocks[1].querySelector("code")?.textContent).toBe('{"path": "projects/research/artifacts/evidence/result.json"}\n');
    expect(screen.getAllByRole("button", { name: "Copy exact code" })).toHaveLength(2);
    expect(screen.queryByRole("button", { name: /Run/ })).toBeNull();
    expect(screen.getByText("inline").tagName).toBe("CODE");
  });

  it("recognizes common terminal fence labels as shell commands", () => {
    const onRun = vi.fn();
    const { rerender } = render(
      <AssistantMarkdown content={'```console\nnmap -sV example.test\n```'} durable messageId="m" runnableLanguages={new Set(["bash"])} onRun={onRun} />,
    );
    expect(screen.getByRole("button", { name: "Review and run bash code" })).toBeVisible();
    rerender(<AssistantMarkdown content={'```zsh\ncurl https://example.test\n```'} durable messageId="m" runnableLanguages={new Set(["bash"])} onRun={onRun} />);
    expect(screen.getByRole("button", { name: "Review and run bash code" })).toBeVisible();
  });

  it("runs a durable bash fence in the terminal even without an execution runtime", async () => {
    const user = userEvent.setup();
    const onRun = vi.fn();
    const onRunInTerminal = vi.fn();
    render(<AssistantMarkdown content={'```bash\npwd\n```'} durable messageId="m" runnableLanguages={new Set(["bash"])} onRun={onRun} onRunInTerminal={onRunInTerminal} />);
    await user.click(screen.getByRole("button", { name: "Run bash code in terminal" }));
    expect(onRunInTerminal).toHaveBeenCalledWith(expect.objectContaining({ source: "pwd\n", language: "bash" }));
    expect(onRun).not.toHaveBeenCalled();
  });

  it("copies and runs the whole block once its selection was cleared", async () => {
    const onRun = vi.fn();
    const user = userEvent.setup();
    const { container } = render(<AssistantMarkdown content={"```sh\necho one\necho two\n```"} durable messageId="m" runnableLanguages={new Set(["sh"])} onRun={onRun} />);
    const code = container.querySelector(".assistant-code-block code") as HTMLElement;
    const first = document.createTreeWalker(code, NodeFilter.SHOW_TEXT).nextNode() as Text;
    const range = document.createRange();
    range.setStart(first, 0);
    range.setEnd(first, first.data.length);
    globalThis.getSelection()?.removeAllRanges();
    globalThis.getSelection()?.addRange(range);
    fireEvent.mouseUp(code);
    globalThis.getSelection()?.removeAllRanges();
    fireEvent.mouseUp(code);

    await user.click(screen.getByRole("button", { name: "Review and run sh code" }));
    await waitFor(() => expect(onRun).toHaveBeenCalledTimes(1));
    expect(onRun.mock.calls[0][0].source).toBe("echo one\necho two\n");
  });

  it("uses a selection that the press on Run itself clears", async () => {
    const onRun = vi.fn();
    const { container } = render(<AssistantMarkdown content={"```sh\necho one\necho two\n```"} durable messageId="m" runnableLanguages={new Set(["sh"])} onRun={onRun} />);
    const code = container.querySelector(".assistant-code-block code") as HTMLElement;
    const first = document.createTreeWalker(code, NodeFilter.SHOW_TEXT).nextNode() as Text;
    const range = document.createRange();
    range.setStart(first, 0);
    range.setEnd(first, first.data.length);
    globalThis.getSelection()?.removeAllRanges();
    globalThis.getSelection()?.addRange(range);
    const run = screen.getByRole("button", { name: "Review and run sh code" });
    fireEvent.pointerDown(run);
    globalThis.getSelection()?.removeAllRanges();
    fireEvent.click(run);
    await waitFor(() => expect(onRun).toHaveBeenCalledTimes(1));
    expect(onRun.mock.calls[0][0].source).toBe(first.data);

    fireEvent.pointerDown(document.body);
    fireEvent.pointerDown(run);
    fireEvent.click(run);
    await waitFor(() => expect(onRun).toHaveBeenCalledTimes(2));
    expect(onRun.mock.calls[1][0].source).toBe("echo one\necho two\n");
  });
});
