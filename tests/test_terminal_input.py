"""Composer and picker input: typed-ahead commands and multi-word picker search."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from nebula.terminal.state import Draft
from nebula.terminal.tui import TuiUI
from nebula.terminal.ui import TerminalUI
from nebula.terminal.workflows import goal_fields
from tests.test_terminal_shell import make_shell


def test_space_toggles_only_before_a_search_is_typed() -> None:
    async def run() -> None:
        ui = TuiUI()
        items = [
            {"id": "all", "name": "Select all 2 conversations"},
            {"id": "one", "name": "Release notes"},
        ]
        task = asyncio.create_task(ui.multiple("Select conversations", items, []))
        await asyncio.sleep(0)
        ui._menu_move(2)
        ui._menu_space()  # Empty search: Space toggles the highlighted row.
        assert ui._picker.checked == ["one"]
        ui._menu_space()
        assert ui._picker.checked == []
        ui._modal_input.buffer.insert_text("Select")
        ui._menu_space()
        ui._modal_input.buffer.insert_text("all")
        assert ui._modal_input.text == "Select all"
        assert ui._picker.checked == []
        assert [row["id"] for row in ui._matching_items()] == ["all"]
        ui._menu_select()
        assert ui._picker.checked == ["all"]
        ui._menu_commit()
        assert await task == ["all"]

    asyncio.run(run())


def test_enter_while_a_command_finishes_runs_the_entry_next() -> None:
    async def run() -> None:
        ui = TuiUI()
        ui.composer.text = "/status"
        ui._submit_main()  # No prompt is waiting: the entry is kept, not dropped.
        assert ui.composer.text == ""
        assert "Next: /status" in ui._footer_text()
        assert await ui.ask("You", main=True) == "/status"
        assert ui._typed_ahead is None

    asyncio.run(run())


def test_ctrl_c_returns_a_typed_ahead_entry_for_editing() -> None:
    ui = TuiUI()
    ui.composer.text = "Follow up on the logs"
    ui._submit_main()
    ui._interrupt()
    assert ui.composer.text == "Follow up on the logs"
    assert ui._typed_ahead is None


def test_a_prefilled_prompt_continues_after_its_default() -> None:
    async def run() -> None:
        ui = TuiUI()
        task = asyncio.create_task(ui.ask("Work item title", default="Parser chat"))
        await asyncio.sleep(0)
        assert ui._modal_input.buffer.cursor_position == len("Parser chat")
        ui._modal_input.buffer.insert_text(" follow-up")
        assert ui._modal_input.text == "Parser chat follow-up"
        ui._prompt_future.set_result(ui._modal_input.text)
        assert await task == "Parser chat follow-up"

    asyncio.run(run())


def test_ctrl_c_returns_a_typed_ahead_entry_above_newer_text() -> None:
    ui = TuiUI()
    ui.composer.text = "Follow up on the logs"
    ui._submit_main()
    ui.composer.text = "and a longer message"
    ui._interrupt()
    assert ui.composer.text == "Follow up on the logs\nand a longer message"
    assert ui._typed_ahead is None


def test_a_multiline_prompt_adds_lines_until_enter() -> None:
    async def run() -> None:
        with create_pipe_input() as keys:
            with create_app_session(input=keys, output=DummyOutput()):
                ui = TuiUI()
                await ui.start()
                labels = []
                ask = ui.ask

                async def labelled(label: str, **kwargs):
                    labels.append(label)
                    return await ask(label, **kwargs)

                ui.ask = labelled
                task = asyncio.create_task(goal_fields(SimpleNamespace(ui=ui)))

                async def answer(label: str, text: str) -> None:
                    async with asyncio.timeout(10):
                        while not (
                            labels and labels[-1].startswith(label) and ui._modal_input
                        ):
                            await asyncio.sleep(0.01)
                    keys.send_text(text)

                await answer("Goal objective", "Objective\r")
                await answer("Completion criteria", "First\x1b\rSecond\r")
                await answer("Plan steps", "Read\x1b\rWrite\r")
                for label in ("Resume", "Token", "Active-time", "Step", "Child"):
                    await answer(label, "\r")
                fields = await asyncio.wait_for(task, 10)
                await ui.close()
        assert fields["completion_criteria"] == ["First", "Second"]
        assert fields["plan"] == ["Read", "Write"]

    asyncio.run(run())


def test_a_plain_multiline_prompt_reads_until_a_blank_line(monkeypatch) -> None:
    lines = iter(["First", "Second", ""])
    monkeypatch.setattr("builtins.input", lambda _label: next(lines))
    ui = TerminalUI(plain=True)
    assert asyncio.run(ui.ask("Criteria", multiline=True)) == "First\nSecond"


def test_loading_more_during_a_search_keeps_the_visible_match_selected() -> None:
    async def run() -> None:
        ui = TuiUI()
        gate = asyncio.Event()
        pages = iter([[{"id": f"n{i}", "name": f"other {i}"} for i in range(50)], []])

        async def more():
            await gate.wait()
            return next(pages)

        items = [{"id": f"c{i}", "name": f"chat {i}"} for i in range(50)]
        items += [{"id": "x1", "name": "alpha one"}, {"id": "x2", "name": "alpha two"}]
        task = asyncio.create_task(ui.choose("Conversations", items, more=more))
        await asyncio.sleep(0)
        ui._menu_move(999)
        ui._menu_select()
        await asyncio.sleep(0)
        ui._modal_input.buffer.insert_text("alpha")
        gate.set()
        await asyncio.sleep(0.01)
        assert " › alpha one" in ui._menu_text()

        # Without a search the first new row is selected, or the last row when
        # Core has no more.
        ui._modal_input.text = ""
        ui._menu_move(999)
        await ui._load_more(ui._picker)
        assert " › other 49" in ui._menu_text()
        ui._modal_input.text = "alpha"
        ui._menu_select()
        assert (await task)["id"] == "x1"

    asyncio.run(run())


def test_a_kept_draft_survives_typing_while_a_function_key_command_runs() -> None:
    async def run() -> None:
        ui = TuiUI()

        async def prompt(draft: str) -> asyncio.Task[str]:
            task = asyncio.create_task(ui.ask("You", default=draft, main=True))
            await asyncio.sleep(0)
            return task

        task = await prompt("")
        ui.composer.text = "Draft"
        ui._shortcut("activity")
        assert await task == "/activity"
        draft = ui.take_preserved_draft()
        ui.composer.text = "typed"
        task = await prompt(draft)
        assert ui.composer.text == "Draft\ntyped"

        # A command typed meanwhile stays one; the draft returns behind it.
        ui._shortcut("activity")
        await task
        draft = ui.take_preserved_draft()
        ui.composer.text = "/sta"
        task = await prompt(draft)
        assert ui.composer.text == "/sta"
        ui._interrupt()
        assert ui.composer.text == "Draft\ntyped"

        # Sending a message instead leaves the draft in the composer.
        ui._shortcut("activity")
        await task
        draft = ui.take_preserved_draft()
        ui.composer.text = "/sta"
        task = await prompt(draft)
        ui.composer.text = "Quick question"
        ui._submit_main()
        assert await task == "Quick question"
        assert ui.composer.text == "Draft\ntyped"

        # A draft the composer already holds is not added twice.
        task = await prompt("Draft\ntyped")
        ui.composer.buffer.insert_text(" more")
        ui._typed_ahead = "/status"
        ui._complete_main(EOFError())
        await asyncio.gather(task, return_exceptions=True)
        assert await (await prompt("Draft\ntyped")) == "/status"
        assert ui.composer.text == "Draft\ntyped more"

    asyncio.run(run())


def test_a_message_core_rejects_after_the_prompt_returned_is_shown_again(
    tmp_path,
) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"detail": "The model is not available."})

    async def run() -> None:
        ui = TuiUI()
        shell = make_shell(tmp_path, refuse, ui=ui)
        view = shell.current()

        async def rejected(typed: str) -> asyncio.Task[str]:
            task = asyncio.create_task(ui.ask("You", main=True))
            await asyncio.sleep(0)
            ui.composer.text = typed
            view.pending_draft, view.draft = Draft("Long question"), Draft()
            await shell.stream(view, "POST", "chat/completions", {})
            assert view.draft.text == "Long question"
            return task

        task = await rejected("typed meanwhile")
        assert ui.composer.text == "Long question\ntyped meanwhile"
        ui._submit_main()
        assert await task == "Long question\ntyped meanwhile"

        # A command typed meanwhile runs alone; the message returns after it.
        task = await rejected("/status")
        assert ui.composer.text == "/status"
        ui._submit_main()
        assert await task == "/status"
        task = asyncio.create_task(ui.ask("You", default=view.draft.text, main=True))
        await asyncio.sleep(0)
        assert ui.composer.text == "Long question"
        ui._complete_main(EOFError())
        await asyncio.gather(task, return_exceptions=True)
        await shell.api.close()

        # Plain mode cannot change the open prompt, so it prints the message.
        shell = make_shell(tmp_path, refuse)
        view = shell.current()
        view.pending_draft = Draft("Long question")
        await shell.stream(view, "POST", "chat/completions", {})
        assert any("Long question" in line for line in shell.ui.output)
        await shell.api.close()

    asyncio.run(run())
