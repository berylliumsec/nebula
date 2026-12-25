"""Focused, network-free contracts for the independently installable client."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json

import httpx
import pytest

from nebula.terminal import workflows
from nebula.terminal.attachments import excerpt
from nebula.terminal.settings import select_mcp_servers, select_skill
from nebula.terminal.shell import Shell
from nebula.terminal.state import Cursor, Draft, View
from nebula.terminal.transport import (
    ApiError,
    AsyncApi,
    ClientError,
    Settings,
    terminal_text,
)
from nebula.terminal.ui import CancelledInput, toggle_selection

CORE = "https://core.example:8765"
PROJECT = {"id": "project-a", "name": "Project A"}
SESSION = {
    "id": "chat-a",
    "engagement_id": "project-a",
    "title": "Main A",
    "backend": "provider",
    "revision": 2,
    "metadata": {},
}
CONFIG = {
    "backend": "provider",
    "profile_id": "provider-a",
    "model": "fixture-model",
    "include_knowledge": False,
    "tools_enabled": False,
    "harness_cyber_access_program": "automatic",
    "mcp_server_ids": [],
    "hook_ids": [],
}
ENTRY = {
    "device_id": "device-a",
    "device_token": "synthetic-device",
    "csrf_token": "synthetic-csrf",
}


class UI:
    def __init__(self, answers=(), choices=(), confirms=()):
        self.answers = iter(answers)
        self.choices = iter(choices)
        self.confirms = iter(confirms)
        self.output = []
        self.prompts = []
        self.status = ""

    def say(self, value=""):
        self.output.append(str(value))

    def delta(self, value):
        self.output.append(str(value))

    def markdown(self, value):
        self.output.append(str(value))

    async def ask(self, label, **kwargs):
        self.prompts.append((label, kwargs))
        return next(self.answers)

    async def choose(self, title, items, *, selected=None, **kwargs):
        if selected:
            matches = [
                item
                for item in items
                if item["id"] == selected or item["name"] == selected
            ]
            assert len(matches) == 1, (title, items, selected)
            return matches[0]
        answer = next(self.choices)
        return next(item for item in items if item["id"] == answer)

    async def confirm(self, text):
        self.prompts.append((text, {}))
        return next(self.confirms)

    async def multiple(self, title, items, selected):
        return next(self.choices)


def make_shell(tmp_path, handler, *, ui=None, saved=True):
    settings = Settings(tmp_path / "chat.json", {"cores": {CORE: dict(ENTRY)}}, CORE)
    api = AsyncApi(settings, transport=httpx.MockTransport(handler))
    shell = Shell(settings, ui=ui or UI(), api=api)
    shell.view = View(
        copy.deepcopy(PROJECT),
        copy.deepcopy(SESSION) if saved else None,
        copy.deepcopy(CONFIG),
    )
    shell.profiles["provider-a"] = {
        "id": "provider-a",
        "is_local": True,
        "provider_type": "vllm",
    }
    return shell


def test_slash_commands_follow_selected_conversation_state(tmp_path):
    shell = make_shell(tmp_path, lambda request: pytest.fail(str(request.url)))
    shell.view = None
    assert shell.available_commands() == [
        "projects",
        "core",
        "help",
        "commands",
        "quit",
    ]

    shell.view = View(copy.deepcopy(PROJECT), None, copy.deepcopy(CONFIG))
    fresh = shell.available_commands()
    assert fresh[:3] == ["model", "settings", "skills"]
    assert "model" in fresh and "goal" in fresh
    assert "history" not in fresh and "stop" not in fresh

    shell.view.session = copy.deepcopy(SESSION)
    saved = shell.available_commands()
    assert "history" in saved and "chat" in saved and "schedule" in saved
    assert "approvals" not in saved and "input" not in saved
    shell._known_busy = True
    shell._pending_kinds = {"approval"}
    busy = shell.available_commands()
    assert busy[:5] == ["approvals", "status", "follow", "now", "stop"]
    assert "input" not in busy

    shell._pending_kinds = {"input"}
    shell.view.config["backend"] = "harness"
    harness = shell.available_commands()
    assert harness[0] == "input"
    assert "steer" in harness and "schedule" not in harness

    shell.view.session["metadata"] = {"control_assistant": True}
    assert "chat" not in shell.available_commands()

    asyncio.run(
        shell.status(
            state={
                "session_id": "chat-a",
                "busy": True,
                "pending": [
                    {"id": "question-a", "kind": "input", "text": "Answer question"}
                ],
                "detail": "Review the pending action.",
            },
            quiet=True,
        )
    )
    assert "input" in shell.available_commands()
    assert "approvals" not in shell.available_commands()
    asyncio.run(
        shell.status(
            state={"session_id": "chat-a", "busy": False, "pending": []},
            quiet=True,
        )
    )
    assert "input" not in shell.available_commands()


def response(data, status=200):
    return httpx.Response(status, json=data)


def frame(event, **data):
    return f"event: {event}\ndata: {json.dumps({'type': event, **data})}\n\n".encode()


def test_stream_reports_acceptance_and_tool_progress_before_answer(tmp_path):
    class FeedbackUI(UI):
        def activity(self, value):
            self.output.append("Activity: " + value)

        def submission(self, value, **kwargs):
            self.output.append("Sending to Core")

    frames = b"".join(
        [
            frame("started", turn_id="turn-a"),
            frame("tool_started", turn_id="turn-a", display_name="Search index"),
            frame("tool_completed", turn_id="turn-a", display_name="Search index"),
            frame("delta", turn_id="turn-a", delta="Found it."),
            frame("done", turn_id="turn-a", message={"content": "Found it."}),
        ]
    )

    def handler(_request):
        return httpx.Response(200, content=frames)

    async def run():
        ui = FeedbackUI()
        shell = make_shell(tmp_path, handler, ui=ui)
        await shell.stream(shell.current(), "GET", "chat/turns/turn-a/events")
        assert "Activity: Core accepted turn" in ui.output
        assert "Activity: Tool: Search index" in ui.output
        assert "Activity: Tool finished: Search index" in ui.output
        assert "Found it." in ui.output
        assert ui.output.index("Activity: Tool: Search index") < ui.output.index(
            "Found it."
        )
        await shell.api.close()

    asyncio.run(run())


def test_browser_handoff_receipt_is_not_reported_as_finished(tmp_path):
    class FeedbackUI(UI):
        def activity(self, value):
            self.output.append("Activity: " + value)

    handoff = {
        "state": "pending_browser_apply",
        "client_action": {"kind": "note_delete", "project_id": "project-a"},
        "butler_operation": "nebula.notes.delete",
    }
    frames = b"".join(
        [
            frame("started", turn_id="turn-a"),
            frame(
                "tool_completed",
                turn_id="turn-a",
                capability="nebula.capabilities.change",
                display_name="Butler change",
                status="completed",
                receipt=handoff,
            ),
            frame("done", turn_id="turn-a", message={"content": "Asked."}),
        ]
    )

    async def run():
        ui = FeedbackUI()
        shell = make_shell(
            tmp_path, lambda _request: httpx.Response(200, content=frames), ui=ui
        )
        await shell.stream(shell.current(), "GET", "chat/turns/turn-a/events")
        assert not any("Tool finished" in line for line in ui.output)
        assert (
            "nebula.notes.delete needs the Nebula web app. The terminal cannot "
            "apply it, so nothing changed; open the project in the Nebula web "
            "app to finish it."
        ) in ui.output
        assert "Activity: Needs the Nebula web app: Butler change" in ui.output
        await shell.api.close()

    asyncio.run(run())


def test_browser_handoff_notice_reads_provider_and_harness_receipts():
    from nebula.terminal.transport import browser_handoff_notice

    handoff = {"state": "pending_browser_apply", "client_action": {"kind": "x"}}
    assert browser_handoff_notice({"receipt": {"state": "core_records_saved"}}) is None
    assert browser_handoff_notice({"display_name": "Search", "receipt": None}) is None
    assert "needs the Nebula web app" in browser_handoff_notice(
        {"capability": "nebula.capabilities.change", "receipt": handoff}
    )
    # Harness MCP results carry the receipt as text content.
    harness = {
        "tool_name": "nebula.capabilities.change",
        "payload": {"result": [{"type": "text", "text": json.dumps(handoff)}]},
    }
    assert browser_handoff_notice(harness).startswith(
        "nebula.capabilities.change needs the Nebula web app"
    )
    assert browser_handoff_notice({"payload": {"result": "plain text"}}) is None


def test_older_core_gets_the_assistant_turn_without_the_client_surface(tmp_path):
    older_core_422 = {
        "detail": [
            {
                "type": "extra_forbidden",
                "loc": ["body", "client_surface"],
                "msg": "Extra inputs are not permitted",
                "input": "terminal",
            }
        ]
    }
    answer = b"".join(
        [
            frame("started", turn_id="turn-a"),
            frame("done", turn_id="turn-a", message={"content": "Older Core."}),
        ]
    )
    submitted = []

    def handler(request):
        body = json.loads(request.content)
        submitted.append((request.headers["Idempotency-Key"], body))
        if "client_surface" in body:
            return httpx.Response(422, json=older_core_422)
        return httpx.Response(200, content=answer)

    async def run():
        ui = UI()
        shell = make_shell(tmp_path, handler, ui=ui)
        body = {
            "session_id": "session-a",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
            "client_surface": "terminal",
        }
        await shell.stream(shell.current(), "POST", "chat/completions", dict(body))
        assert not any("422" in line for line in ui.output)
        assert "Older Core." in "".join(ui.output)
        # The refused request saved nothing; the turn is sent once more with a
        # new key, and later turns skip the field for this Core.
        await shell.stream(shell.current(), "POST", "chat/completions", dict(body))
        assert [("client_surface" in sent) for _, sent in submitted] == [
            True,
            False,
            False,
        ]
        assert submitted[0][0] != submitted[1][0]
        await shell.api.close()

    asyncio.run(run())


def test_other_validation_errors_are_not_resent_without_the_surface(tmp_path):
    submitted = []

    def handler(request):
        submitted.append(json.loads(request.content))
        return httpx.Response(
            422,
            json={
                "detail": [
                    {
                        "type": "extra_forbidden",
                        "loc": ["body", "unknown_field"],
                        "msg": "Extra inputs are not permitted",
                    }
                ]
            },
        )

    async def run():
        api = make_shell(tmp_path, handler).api
        with pytest.raises(ApiError, match="unknown_field"):
            async for _ in api.events(
                "POST",
                "chat/completions",
                body={"stream": True, "client_surface": "terminal"},
            ):
                pass
        assert len(submitted) == 1
        assert api.client_surface_supported is True
        await api.close()

    asyncio.run(run())


def test_provider_body_uses_saved_settings_and_excludes_harness_fields(tmp_path):
    def handler(request):
        assert request.url.path.endswith("assistant-config")
        return response(
            {"revision": 3, "settings": {**CONFIG, "model": "changed-on-desktop"}}
        )

    async def run():
        shell = make_shell(tmp_path, handler)
        shell.current().draft.skill = {
            "name": "review",
            "path": "/core/project/.agents/skills/review/SKILL.md",
        }
        body = await shell.body("hello")
        assert body["model"] == "changed-on-desktop"
        assert not any(name.startswith("harness_") for name in body)
        assert body["control_assistant"] is False
        assert body["client_surface"] == "terminal"
        assert body["skill"]["path"].startswith("/core/")
        assert body["messages"] == [{"role": "user", "content": "hello"}]
        await shell.api.close()

    asyncio.run(run())


def test_butler_standing_tool_consent_avoids_repeated_confirmation(tmp_path):
    config = {
        **CONFIG,
        "backend": "harness",
        "profile_id": "harness-a",
        "tools_enabled": True,
        "allow_subagents": True,
        "allow_agent_messaging": True,
        "include_knowledge": True,
        "allow_cloud_knowledge": True,
    }

    def handler(request):
        assert request.url.path.endswith("assistant-config")
        return response({"revision": 3, "settings": config})

    async def run():
        ui = UI()
        shell = make_shell(tmp_path, handler, ui=ui)
        shell.current().session["metadata"] = {"control_assistant": True}
        shell.profiles = {
            "harness-a": {
                "privacy": {
                    "local_only": False,
                    "permits_sensitive_data": True,
                    "auto_share_tool_results": True,
                }
            }
        }
        for message in ("First Butler message", "Second Butler message"):
            body = await shell.body(message)
            assert body["control_assistant"] is True
            assert body["allow_cloud_tool_results"] is True
            assert body["allow_cloud_knowledge"] is True
        assert ui.prompts == []

        shell.profiles["harness-a"]["privacy"]["auto_share_tool_results"] = False
        shell.ui = UI(confirms=[True, False])
        assert (await shell.body("Explicitly approved"))["allow_cloud_tool_results"]
        with pytest.raises(CancelledInput):
            await shell.body("Declined")
        assert len(shell.ui.prompts) == 2
        assert all("tool/context results" in prompt for prompt, _ in shell.ui.prompts)
        await shell.api.close()

    asyncio.run(run())


def test_busy_text_queues_once_with_readback_and_does_not_submit(tmp_path):
    calls = []
    queue = {"revision": 0, "items": [], "paused": False}

    def handler(request):
        calls.append((request.method, request.url.path))
        if request.url.path.endswith("assistant-config"):
            return response({"revision": 2, "settings": CONFIG})
        if request.url.path.endswith("pending-turn"):
            return response({"id": "turn-a", "status": "running"})
        if request.method == "POST":
            body = json.loads(request.content)
            assert body["idempotency_key"]
            assert body["request"]["messages"][-1]["content"] == "next message"
            queue.update(revision=1, items=[{"id": "queued-a", "status": "queued"}])
        return response(queue)

    async def run():
        shell = make_shell(tmp_path, handler)
        await shell.send("next message")
        assert shell.current().draft == Draft()
        assert sum(method == "POST" for method, _ in calls) == 1
        assert all(not path.endswith("completions") for _, path in calls)
        await shell.api.close()

    asyncio.run(run())


def test_skill_selection_is_discovered_by_name_on_core(tmp_path):
    def handler(request):
        if request.url.path.endswith("assistant-config"):
            return response({"revision": 2, "settings": CONFIG})
        return response(
            [{"name": "review", "path": "/core/skill/SKILL.md", "source": "project"}]
        )

    async def run():
        shell = make_shell(tmp_path, handler)
        await select_skill(shell, "review")
        assert shell.current().draft.skill == {
            "name": "review",
            "path": "/core/skill/SKILL.md",
        }
        await shell.api.close()

    asyncio.run(run())


def test_skill_multi_selection_is_one_turn_and_harness_native_limit_is_visible(
    tmp_path,
):
    first = {"name": "review", "path": "/core/.agents/skills/review/SKILL.md"}
    second = {"name": "summarize", "path": "/core/.agents/skills/summarize/SKILL.md"}

    def handler(request):
        if request.url.path.endswith("assistant-config"):
            return response({"revision": 2, "settings": CONFIG})
        if request.url.path.endswith("skills"):
            return response([first, second])
        pytest.fail(str(request.url))

    async def run():
        ui = UI(choices=[[first["path"], second["path"]]])
        shell = make_shell(tmp_path, handler, ui=ui)
        await select_skill(shell)
        body = await shell.body("Review this")
        assert body["skill_selections"] == [first, second]
        assert "skill" not in body
        assert [item["name"] for item in shell.current().draft.skills] == [
            "review",
            "summarize",
        ]
        shell.current().draft = Draft()
        assert "skill_selections" not in await shell.body("Next turn")
        await shell.api.close()

    asyncio.run(run())
    items = [
        {"id": "a", "selection_group": "native", "selection_group_limit": 1},
        {"id": "b", "selection_group": "native", "selection_group_limit": 1},
    ]
    chosen = ["a"]
    assert "replaced" in toggle_selection(items, chosen, items[1])
    assert chosen == ["b"]
    stale = ["missing"]
    assert (
        toggle_selection(
            [{"id": "missing", "disabled": True}],
            stale,
            {"id": "missing", "disabled": True},
        )
        == ""
    )
    assert stale == []


def test_skill_picker_can_remove_a_selection_missing_from_core(tmp_path):
    stale = {"name": "missing", "path": "/core/old/SKILL.md"}

    def handler(request):
        if request.url.path.endswith("assistant-config"):
            return response({"revision": 2, "settings": CONFIG})
        if request.url.path.endswith("skills"):
            return response([])
        pytest.fail(str(request.url))

    class StaleUI(UI):
        async def multiple(self, title, items, selected):
            assert selected == [stale["path"]]
            assert items[0]["id"] == stale["path"]
            assert items[0]["disabled"] is True
            return []

    async def run():
        shell = make_shell(tmp_path, handler, ui=StaleUI())
        shell.current().draft.skills = [stale]
        await select_skill(shell)
        assert shell.current().draft.skills == []
        await shell.api.close()

    asyncio.run(run())


def test_mcp_picker_pages_filters_and_saves_only_selected_project_servers(tmp_path):
    config = copy.deepcopy(CONFIG)
    revisions = 2
    writes = []
    page_calls = []
    visible = {
        "id": "visible",
        "name": "visible",
        "enabled": True,
        "metadata": {"engagement_id": "project-a"},
        "capabilities": {
            "checked_at": "2026-01-01T00:00:00Z",
            "tools": [{"name": "read"}],
        },
    }
    foreign = {
        **visible,
        "id": "foreign",
        "name": "foreign",
        "metadata": {"engagement_id": "other"},
    }
    unprobed = {
        **visible,
        "id": "unprobed",
        "name": "unprobed",
        "capabilities": {"tools": []},
    }
    fillers = [{**foreign, "id": f"filler-{number}"} for number in range(497)]
    remembered = []

    def handler(request):
        nonlocal revisions
        if request.url.path.endswith("assistant-config"):
            if request.method == "PATCH":
                patch = json.loads(request.content)
                writes.append(patch["settings"])
                config.update(patch["settings"])
                revisions += 1
            return response({"revision": revisions, "settings": config})
        if request.url.path.endswith("engagements/project-a/assistant-defaults"):
            remembered.append(json.loads(request.content))
            return response({"mcp_server_ids": ["visible", "second"]})
        if request.url.path.endswith("mcp-servers"):
            assert "engagement_id" not in request.url.params
            offset = int(request.url.params["offset"])
            page_calls.append(offset)
            return response(
                (
                    [visible, foreign, unprobed, *fillers]
                    if offset == 0
                    else [{**visible, "id": "second", "name": "second"}]
                )
            )
        pytest.fail(str(request.url))

    async def run():
        ui = UI(choices=[["visible", "second"]])
        shell = make_shell(tmp_path, handler, ui=ui)
        await select_mcp_servers(shell)
        assert page_calls == [0, 500]
        assert writes == [{"mcp_server_ids": ["visible", "second"]}]
        assert shell.current().config["mcp_server_ids"] == ["visible", "second"]
        # Like the GUI, the choice becomes the project default for new chats.
        assert remembered == [{"changes": {"mcp_server_ids": ["visible", "second"]}}]
        await shell.api.close()

    asyncio.run(run())


def test_stream_consumes_skill_once_and_preserves_distinct_turn_ids(tmp_path):
    content = b"".join(
        [
            frame(
                "started",
                session_id="chat-a",
                turn_id="chat-turn",
                harness_turn_id="vendor-turn",
                sequence=1,
            ),
            frame("message_delta", delta="Hello ", sequence=2),
            frame("message_delta", delta="world", sequence=3),
            frame("done", message={"content": "Hello world"}, sequence=4),
        ]
    )

    async def run():
        shell = make_shell(tmp_path, lambda _: httpx.Response(200, content=content))
        view = shell.current()
        view.draft.skill = {"name": "review", "path": "/core/skill"}
        await shell.stream(view, "POST", "chat/completions", {})
        assert view.cursor.turn_id == "chat-turn"
        assert view.cursor.harness_turn_id == "vendor-turn"
        assert view.draft.skill is None and view.pending_draft is None
        assert view.cursor.text == "Hello world"
        assert "Hello " in shell.ui.output and "world" in shell.ui.output
        await shell.api.close()

    asyncio.run(run())


def test_follow_started_replay_keeps_unsent_draft_and_skill(tmp_path):
    content = frame(
        "started", session_id="chat-a", turn_id="turn-a", sequence=1
    ) + frame("done", message={"content": "saved"}, sequence=2)

    async def run():
        shell = make_shell(tmp_path, lambda _: httpx.Response(200, content=content))
        draft = Draft(text="unsent", skill={"name": "review", "path": "/core/skill"})
        shell.current().draft = draft
        await shell.stream(shell.current(), "GET", "chat/turns/turn-a/events")
        assert shell.current().draft is draft
        await shell.api.close()

    asyncio.run(run())


def test_late_stream_events_cannot_enter_another_conversation(tmp_path):
    content = frame("message_delta", delta="old response", sequence=2)

    async def run():
        shell = make_shell(tmp_path, lambda _: httpx.Response(200, content=content))
        old_view = shell.current()
        shell.view = View({"id": "project-b", "name": "Other"})
        await shell.stream(old_view, "GET", "chat/turns/old/events")
        assert shell.ui.output == []
        assert shell.current().project_id == "project-b"
        await shell.api.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "sequence,epoch,expected", [(2, "a", False), (3, "a", True), (1, "b", True)]
)
def test_cursor_replay_and_epoch_reset(sequence, epoch, expected):
    cursor = Cursor(sequence=2, epoch="a", text="previous")
    assert cursor.accept({"sequence": sequence, "epoch": epoch}) is expected
    if epoch == "b":
        assert cursor.text == "" and cursor.sequence == 1


def test_uncertain_submission_is_not_retried(tmp_path):
    seen = []

    def handler(request):
        seen.append(request)
        raise httpx.ReadError("lost acceptance", request=request)

    async def run():
        shell = make_shell(tmp_path, handler, saved=False)
        view = shell.current()
        view.draft.text = "retain this message"
        await shell.stream(view, "POST", "chat/completions", {})
        assert view.uncertain and view.draft.text == "retain this message"
        with pytest.raises(ClientError, match="uncertain"):
            await shell.send("retain this message")
        assert [request.method for request in seen].count("POST") == 1
        await shell.api.close()

    asyncio.run(run())


def _submission_core(outcomes, lookup=None, answer=None):
    """A Core whose completions follow ``outcomes`` and record what they got."""
    posts = []

    def handler(request):
        path = request.url.path
        if path.endswith("chat/completions"):
            posts.append(
                (
                    request.headers["Idempotency-Key"],
                    json.loads(request.content)["messages"][0]["content"],
                )
            )
            outcome = outcomes[len(posts) - 1]
            if isinstance(outcome, type):
                raise outcome("lost", request=request)
            return httpx.Response(
                200,
                content=frame("started", turn_id="t", session_id="chat-a", sequence=1)
                + frame("done", turn_id="t", sequence=2, message={"content": "hi"}),
                headers={"content-type": "text/event-stream"},
            )
        if path.endswith("requests/lookup"):
            assert request.url.params["idempotency_key"] == posts[-1][0]
            return lookup
        if path.endswith("requests/command-a/response"):
            return answer
        if path.endswith("/assistant-config"):
            return response({"settings": CONFIG, "revision": 2})
        if path.endswith("/pending-turn"):
            return response(None)
        return response([])

    return handler, posts


def _lose_then_send(tmp_path, core, *, confirms=(), text="first try"):
    handler, posts = core

    async def run():
        shell = make_shell(tmp_path, handler, ui=UI(confirms=confirms))
        await shell.send("first try")
        await shell.stream_task
        lost = shell.current().uncertain
        assert shell.current().draft.text == "first try"
        refused = None
        try:
            await shell.send(text)
            await shell.stream_task
        except ClientError as exc:
            refused = str(exc)
        await shell.api.close()
        return lost, refused, shell.current(), posts

    return asyncio.run(run())


def test_a_message_that_never_reached_core_can_be_sent_again(tmp_path):
    core = _submission_core([httpx.ConnectError, None])

    lost, refused, view, posts = _lose_then_send(tmp_path, core)

    assert not lost and refused is None and not view.uncertain
    assert [text for _, text in posts] == ["first try", "first try"]


def test_an_unsaved_uncertain_message_is_resent_under_its_own_identity(tmp_path):
    unsaved = response({"detail": "Accepted request is unavailable"}, 404)
    core = _submission_core([httpx.ReadError, None], unsaved)

    lost, refused, view, posts = _lose_then_send(tmp_path, core)

    # One key for both, so Core keeps one message even if the first still lands.
    assert lost and refused is None and not view.uncertain
    assert len(posts) == 2 and posts[0] == posts[1]


@pytest.mark.parametrize("text", ["first try", "something else"])
def test_a_saved_uncertain_message_is_never_resent(tmp_path, text):
    saved = response({"command_id": "command-a", "state": "running"})
    core = _submission_core([httpx.ReadError], saved, response({}))

    lost, refused, view, posts = _lose_then_send(tmp_path, core, text=text)

    assert lost and "Core has your previous message" in refused
    assert len(posts) == 1 and not view.uncertain
    assert view.draft.text == ("" if text == "first try" else text)


def test_a_refused_uncertain_message_reports_the_refusal(tmp_path):
    saved = response({"command_id": "command-a", "state": "succeeded"})
    refusal = response({"detail": "The project is held."}, 409)
    core = _submission_core([httpx.ReadError], saved, refusal)

    _, refused, view, posts = _lose_then_send(tmp_path, core)

    assert "The project is held." in refused and len(posts) == 1
    assert not view.uncertain and view.draft.text == "first try"


@pytest.mark.parametrize("confirmed", [True, False])
def test_a_core_without_saved_requests_needs_the_operator(tmp_path, confirmed):
    unknown = response({"detail": "Not Found"}, 404)
    core = _submission_core([httpx.ReadError, None], unknown)

    lost, refused, view, posts = _lose_then_send(tmp_path, core, confirms=[confirmed])

    assert lost and view.uncertain is not confirmed
    assert len(posts) == (2 if confirmed else 1)
    assert (refused is None) is confirmed


def test_answer_with_unicode_line_separators_is_one_frame(tmp_path):
    text = "one\u2028two\u2029three\u0085four"
    done = {"type": "done", "turn_id": "t", "message": {"content": text}}

    def handler(request):
        if request.url.path.endswith("/assistant-config"):
            return response({"settings": CONFIG, "revision": 2})
        if request.url.path.endswith("/pending-turn"):
            return response(None)
        if request.url.path.endswith("chat/completions"):
            raw = json.dumps(done, ensure_ascii=False)
            return httpx.Response(
                200, content=f"event: done\r\ndata: {raw}\r\n\r\n".encode()
            )
        return response([])

    async def run():
        shell = make_shell(tmp_path, handler)
        await shell.send("hello")
        await shell.stream_task
        await shell.api.close()
        assert "Response complete." in shell.ui.output

    asyncio.run(run())


def test_stale_setting_is_not_overwritten_or_retried(tmp_path):
    writes = []
    revision = 7
    stored = {**CONFIG, "planning_enabled": False}

    class ConcurrentUI(UI):
        async def choose(self, *args, **kwargs):
            nonlocal revision
            result = await super().choose(*args, **kwargs)
            # A different device writes after this menu's snapshot was shown.
            revision = 8
            return result

    def handler(request):
        if request.method == "PATCH":
            body = json.loads(request.content)
            writes.append(body)
            if body["expected_revision"] != revision:
                return response({"detail": "revision conflict"}, 409)
            stored.update(body["settings"])
            return response({"revision": revision, "settings": stored})
        if request.url.path.endswith(("/providers", "/harnesses")):
            return response([])
        return response({"revision": revision, "settings": stored})

    async def run():
        shell = make_shell(
            tmp_path, handler, ui=ConcurrentUI(choices=["planning_enabled"])
        )
        with pytest.raises(ApiError, match="revision conflict"):
            await shell.command("/settings")
        assert writes == [
            {"expected_revision": 7, "settings": {"planning_enabled": True}}
        ]
        assert stored["planning_enabled"] is False
        await shell.api.close()

    asyncio.run(run())


@pytest.mark.parametrize("hash_field", ["sha256", "preview_sha256"])
def test_excerpt_preserves_exact_whitespace_and_hash(tmp_path, hash_field):
    async def run():
        shell = make_shell(tmp_path, lambda _: response({}), ui=UI(confirms=[True]))
        text = "  selected text\n\n"
        await excerpt(
            shell,
            {
                "text": text,
                "label": "notes.md",
                hash_field: hashlib.sha256(text.encode()).hexdigest(),
            },
            "workspace_file",
            "notes.md",
        )
        item = shell.current().draft.contexts[0]
        assert item["text"] == text
        assert item["sha256"] == hashlib.sha256(text.encode()).hexdigest()
        await shell.api.close()

    asyncio.run(run())


@pytest.mark.parametrize("hash_field", ["sha256", "preview_sha256"])
def test_excerpt_rejects_mismatched_hash_before_attaching(tmp_path, hash_field):
    async def run():
        shell = make_shell(tmp_path, lambda _: response({}))
        with pytest.raises(ClientError, match="hash"):
            await excerpt(
                shell, {"text": "text", hash_field: "0" * 64}, "knowledge", "source-a"
            )
        assert not shell.current().draft.contexts
        await shell.api.close()

    asyncio.run(run())


def test_origin_cookies_and_csrf_are_scoped_and_redirects_refused(tmp_path):
    async def run():
        def handler(request):
            assert str(request.url).startswith(CORE + "/api/v1/")
            assert request.headers["origin"] == CORE
            assert request.headers["x-nebula-csrf"] == ENTRY["csrf_token"]
            assert ENTRY["device_token"] in request.headers["cookie"]
            assert "authorization" not in request.headers
            return httpx.Response(307, headers={"location": "https://other.example"})

        shell = make_shell(tmp_path, handler)
        with pytest.raises(ClientError, match="redirected"):
            await shell.api.request("POST", "chat/completions", json={})
        with pytest.raises(ClientError, match="within"):
            await shell.api.request("GET", "https://other.example")
        await shell.api.close()

    asyncio.run(run())


def test_secret_question_answers_use_hidden_input_and_are_not_rendered(tmp_path):
    sent = []
    question = {
        "id": "question-a",
        "chat_session_id": SESSION["id"],
        "prompt": "Private answer",
        "kind": "user_input",
        "contains_secret": True,
        "status": "pending",
        "questions": [{"id": "answer-a", "question": "Answer"}],
    }

    def handler(request):
        if request.url.path.endswith("/state"):
            return response({"harness_turn_id": "vendor-turn"})
        if request.method == "POST":
            sent.append(json.loads(request.content))
            question["status"] = "answered"
            return response(question)
        return response([question])

    async def run():
        ui = UI(answers=["sensitive-answer"], choices=["question-a", "answer"])
        shell = make_shell(tmp_path, handler, ui=ui)
        await workflows.input_question(shell, [])
        assert sent[0]["response"] == {"answer-a": "sensitive-answer"}
        assert ui.prompts[0][1]["secret"] is True
        assert "sensitive-answer" not in "\n".join(ui.output)
        assert "sensitive-answer" not in json.dumps(shell.settings.data)
        await shell.api.close()

    asyncio.run(run())


def test_terminal_control_sequences_are_removed_from_model_output():
    assert (
        terminal_text("hello\x1b]52;c;clipboard\x07\x1b[31m world\x00") == "hello world"
    )


def test_submitting_text_is_removed_from_the_next_prompt_immediately(tmp_path):
    async def run():
        shell = make_shell(
            tmp_path,
            lambda request: (
                response({"revision": 2, "settings": CONFIG})
                if request.url.path.endswith("assistant-config")
                else response(None)
            ),
        )
        await shell.send("first message")
        assert shell.current().draft.text == ""
        assert shell.current().pending_draft.text == "first message"
        await shell.detach()
        await shell.api.close()

    asyncio.run(run())


def test_reconnect_state_failure_never_repeats_post(tmp_path, monkeypatch):
    seen = []

    class Broken(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield frame("started", session_id="chat-a", turn_id="turn-a", sequence=1)
            raise httpx.ReadError("stream disconnected")

    state_calls = 0

    def handler(request):
        nonlocal state_calls
        seen.append((request.method, request.url.path))
        if request.method == "POST":
            return httpx.Response(200, stream=Broken())
        if request.url.path.endswith("/state"):
            state_calls += 1
            if state_calls == 1:
                raise httpx.ReadError("state disconnected", request=request)
            return response({"busy": True})
        return httpx.Response(
            200, content=frame("done", message={"content": "saved result"}, sequence=2)
        )

    async def no_wait(*args):
        return None

    monkeypatch.setattr("nebula.terminal.shell.asyncio.sleep", no_wait)

    async def run():
        shell = make_shell(tmp_path, handler)
        await shell.stream(shell.current(), "POST", "chat/completions", {})
        assert sum(method == "POST" for method, _ in seen) == 1
        assert any(
            method == "GET" and path.endswith("/events") for method, path in seen
        )
        await shell.api.close()

    asyncio.run(run())


def test_capacity_queued_acceptance_is_followed_without_a_new_submission(
    tmp_path, monkeypatch
):
    seen = []

    class Broken(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield frame("queued", turn_id="queued-turn", sequence=1)
            raise httpx.ReadError("lost while queued")

    def handler(request):
        seen.append((request.method, str(request.url)))
        if request.method == "POST":
            return httpx.Response(200, stream=Broken())
        return httpx.Response(
            200,
            content=frame(
                "started", session_id="chat-a", turn_id="queued-turn", sequence=2
            )
            + frame("done", message={"content": "finished"}, sequence=3),
        )

    async def no_wait(*args):
        return None

    monkeypatch.setattr("nebula.terminal.shell.asyncio.sleep", no_wait)

    async def run():
        shell = make_shell(tmp_path, handler, saved=False)
        await shell.stream(
            shell.current(), "POST", "chat/completions", {"backend": "provider"}
        )
        assert shell.current().cursor.turn_id == "queued-turn"
        assert shell.current().session_id == "chat-a"
        assert not shell.current().uncertain
        assert [method for method, _ in seen] == ["POST", "GET"]
        await shell.api.close()

    asyncio.run(run())


def test_approval_pause_does_not_reconnect_as_a_network_failure(tmp_path):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(
            200,
            content=frame("started", session_id="chat-a", turn_id="turn-a", sequence=1)
            + frame("approval_required", approval={"id": "approval-a"}, sequence=2),
        )

    async def run():
        shell = make_shell(tmp_path, handler)
        await shell.stream(shell.current(), "POST", "chat/completions", {})
        assert len(seen) == 1
        assert any("Action required" in line for line in shell.ui.output)
        assert not any("Connection lost" in line for line in shell.ui.output)
        await shell.api.close()

    asyncio.run(run())


def test_new_chat_cannot_mutate_the_cached_saved_chat(tmp_path):
    def handler(request):
        if request.url.path.endswith("assistant-config"):
            return response({"revision": 2, "settings": CONFIG})
        if request.url.path.endswith("/state"):
            return response({"busy": False, "detail": "Ready"})
        if request.url.path.endswith("/messages"):
            return response([])
        return response(SESSION)

    async def run():
        shell = make_shell(tmp_path, handler)
        saved = shell.current()
        shell.remember()
        await shell.open_view(PROJECT, None)
        assert shell.current() is not saved
        assert saved.session_id == SESSION["id"]
        await shell.open_view(PROJECT, SESSION)
        assert shell.current() is saved
        await shell.api.close()

    asyncio.run(run())


def test_auth_expiry_during_reconnect_does_not_crash_detach(tmp_path, monkeypatch):
    async def no_wait(*args):
        return None

    monkeypatch.setattr("nebula.terminal.shell.asyncio.sleep", no_wait)

    def handler(request):
        if request.url.path.endswith("/state"):
            return response({"detail": "expired"}, 401)
        return httpx.Response(200, content=b"")

    async def run():
        shell = make_shell(tmp_path, handler)
        shell.current().cursor.turn_id = "turn-a"
        shell.stream_task = asyncio.create_task(
            shell.stream(shell.current(), "GET", "chat/turns/turn-a/events")
        )
        await shell.stream_task
        await shell.detach()
        assert any("Pairing expired" in row for row in shell.ui.output)
        await shell.api.close()

    asyncio.run(run())


def test_queued_new_chat_waits_for_binding_before_accepting_another_send(tmp_path):
    seen = []
    queued = asyncio.Event()
    release = asyncio.Event()

    class Waiting(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield frame("queued", turn_id="turn-a", sequence=1)
            queued.set()
            await release.wait()

    def handler(request):
        seen.append(request)
        return httpx.Response(200, stream=Waiting())

    async def run():
        shell = make_shell(tmp_path, handler, saved=False)
        view = shell.current()
        view.submitting = True
        shell.stream_task = asyncio.create_task(
            shell.stream(view, "POST", "chat/completions", {"backend": "provider"})
        )
        await queued.wait()
        assert view.submitting and view.session is None
        with pytest.raises(ClientError):
            await shell.send("second message")
        assert len(seen) == 1
        assert view.draft.text == "second message"
        await shell.detach()
        await shell.api.close()

    asyncio.run(run())


def test_ssh_environment_menu_uses_discovery_hosts(tmp_path):
    from nebula.terminal.settings import settings

    def handler(request):
        if request.url.path.endswith("assistant-config"):
            return response({"revision": 2, "settings": CONFIG})
        if request.url.path.endswith("ssh-environments"):
            return response(
                {
                    "hosts": [
                        {
                            "alias": "lab",
                            "environment": {
                                "id": "ssh-a",
                                "alias": "lab",
                                "display_name": "Lab",
                                "enabled": True,
                            },
                        }
                    ]
                }
            )
        return response([])

    async def run():
        shell = make_shell(
            tmp_path, handler, ui=UI(choices=["environments", ["ssh-a"], "__done"])
        )
        await settings(shell)
        assert shell.current().environments == ["ssh-a"]
        await shell.api.close()

    asyncio.run(run())


def test_settings_menu_refreshes_core_between_changes_and_exits_on_done(tmp_path):
    from nebula.terminal.settings import settings

    config = copy.deepcopy(CONFIG)
    revision = 2
    writes = []

    def handler(request):
        nonlocal revision
        if request.url.path.endswith("assistant-config"):
            if request.method == "GET":
                return response({"revision": revision, "settings": config})
            patch = json.loads(request.content)
            assert patch["expected_revision"] == revision
            writes.append(patch["settings"])
            config.update(patch["settings"])
            revision += 1
            return response({"revision": revision, "settings": config})
        if request.url.path.endswith(("providers", "harnesses")):
            return response([])
        pytest.fail(str(request.url))

    class TrackingUI(UI):
        def __init__(self):
            super().__init__(choices=["tools_enabled", "include_knowledge", "__done"])
            self.menus = []

        async def choose(self, title, items, **kwargs):
            self.menus.append({item["id"]: item["name"] for item in items})
            return await super().choose(title, items, **kwargs)

    async def run():
        ui = TrackingUI()
        shell = make_shell(tmp_path, handler, ui=ui)
        await settings(shell)
        assert writes == [
            {"tools_enabled": True},
            {"include_knowledge": True},
        ]
        assert len(ui.menus) == 3
        assert ui.menus[0]["tools_enabled"].endswith("off")
        assert ui.menus[1]["tools_enabled"].endswith("on")
        assert ui.menus[1]["include_knowledge"].endswith("off")
        assert ui.menus[2]["include_knowledge"].endswith("on")
        assert ui.menus[2]["__done"] == "Done · return to chat"
        await shell.api.close()

    asyncio.run(run())


def test_provider_model_switch_applies_runtime_even_without_compaction(tmp_path):
    from nebula.terminal.settings import model

    writes = []
    current = dict(CONFIG)

    def handler(request):
        if request.url.path.endswith("assistant-config"):
            return response({"revision": 2, "settings": current})
        if request.url.path.endswith("preflight"):
            return response(
                {"compatible": True, "requires_compaction_confirmation": False}
            )
        if request.url.path.endswith("runtime-switch"):
            writes.append(json.loads(request.content))
            current["model"] = "other-model"
            return response(SESSION)
        if request.url.path.endswith("providers"):
            return response(
                [
                    {
                        "id": "provider-a",
                        "name": "Provider",
                        "enabled": True,
                        "model_allowlist": ["other-model"],
                    }
                ]
            )
        return response([])

    async def run():
        shell = make_shell(
            tmp_path, handler, ui=UI(choices=["provider:provider-a:other-model"])
        )
        await model(shell)
        assert writes[0]["model"] == "other-model"
        assert shell.current().config["model"] == "other-model"
        await shell.api.close()

    asyncio.run(run())


def test_numbered_menu_can_browse_entries_after_twenty(tmp_path):
    from nebula.terminal.ui import TerminalUI

    async def run():
        ui = TerminalUI(plain=True)
        answers = iter(["/next", "5"])
        shown = []

        async def ask(*args, **kwargs):
            return next(answers)

        ui.ask = ask
        ui.say = lambda value="": shown.append(str(value))
        item = await ui.choose(
            "Projects",
            [{"id": str(index), "name": f"Project {index}"} for index in range(25)],
        )
        assert item["id"] == "24"
        assert any("Project 20" in line for line in shown)

    asyncio.run(run())


def test_plain_prompt_cancel_is_not_a_value(monkeypatch):
    from nebula.terminal.ui import CancelledInput, TerminalUI

    monkeypatch.setattr("builtins.input", lambda _: "/cancel")

    async def run():
        with pytest.raises(CancelledInput):
            await TerminalUI(plain=True).ask("Project name")

    asyncio.run(run())


def test_cancelling_a_menu_leaves_the_attached_turn_running(tmp_path):
    from nebula.terminal.ui import CancelledInput

    requests = []

    async def run():
        shell = make_shell(
            tmp_path,
            lambda request: requests.append(request) or response({}),
            ui=UI(answers=["/projects", "/quit"]),
        )
        calls = 0

        async def connect(*args):
            return None

        async def select_project(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls > 1:
                raise CancelledInput()

        shell.connect = connect
        shell.select_project = select_project
        shell.stream_task = asyncio.create_task(asyncio.Event().wait())
        await shell.run()
        assert not requests
        assert calls == 2

    asyncio.run(run())


def test_initial_menu_cancel_closes_gracefully(tmp_path):
    from nebula.terminal.ui import CancelledInput

    async def run():
        shell = make_shell(tmp_path, lambda _: response({}))

        async def connect(*args):
            return None

        async def select_project(*args, **kwargs):
            raise CancelledInput()

        shell.connect = connect
        shell.select_project = select_project
        await shell.run()
        assert shell.api.client.is_closed
        assert any("Terminal closed" in line for line in shell.ui.output)

    asyncio.run(run())


def test_main_prompt_interrupt_stops_detached_selected_turn(tmp_path):
    from nebula.terminal.ui import InterruptedPrompt

    posts = []
    stopped = False

    class InterruptUI(UI):
        async def ask(self, *args, **kwargs):
            if not self.prompts:
                self.prompts.append(("main interrupt", kwargs))
                raise InterruptedPrompt()
            return "/quit"

    def handler(request):
        nonlocal stopped
        if request.method == "POST":
            posts.append(request.url.path)
            stopped = True
            return response({"status": "cancelled"})
        return response(
            {
                "busy": not stopped,
                "turn_id": "selected-turn",
                "actions": ["stop"] if not stopped else [],
                "detail": "Stopped" if stopped else "Working",
            }
        )

    async def run():
        shell = make_shell(tmp_path, handler, ui=InterruptUI())

        async def connect(*args):
            return None

        async def select_project(*args, **kwargs):
            return None

        shell.connect = connect
        shell.select_project = select_project
        assert shell.stream_task is None
        await shell.run()
        assert posts == ["/api/v1/chat/turns/selected-turn/cancel"]

    asyncio.run(run())


@pytest.mark.parametrize(
    "remembered,project", [(True, None), (False, None), (True, "Project A")]
)
def test_explicit_startup_chat_overrides_remembered_selection(
    tmp_path, remembered, project
):
    requested = {**SESSION, "id": "requested-chat", "title": "Requested"}
    leases: list[tuple[str, str]] = []

    def handler(request):
        path = request.url.path
        if path == "/api/v1/engagements":
            return response([PROJECT])
        if path == "/api/v1/engagements/project-a":
            return response(PROJECT)
        if path == "/api/v1/chat-sessions":
            return response([SESSION, requested])
        if path == "/api/v1/chat-sessions/requested-chat":
            return response(requested)
        if path.endswith("/assistant-config"):
            return response({"revision": 2, "settings": CONFIG})
        if path.endswith("/messages"):
            return response([])
        if path.endswith("/state"):
            return response({"busy": False, "detail": "Ready"})
        if path.endswith("/catch-up"):
            return response({"initialized": True, "revision": 1, "items": []})
        if path.startswith("/api/v1/engagements/project-a/view-leases/"):
            leases.append((request.method, path))
            return response({"renew_after_seconds": 30}) if request.method == "PUT" else httpx.Response(204)
        pytest.fail(f"Unexpected startup request: {path}")

    async def run():
        shell = make_shell(
            tmp_path,
            handler,
            ui=UI(answers=["/quit"], choices=["project-a"]),
        )
        if remembered:
            shell.settings.entry["selection"] = {
                "project_id": "project-a",
                "session_id": "chat-a",
            }

        async def connect(*args):
            return None

        shell.connect = connect
        await shell.run(project=project, chat="Requested")
        assert shell.current().session_id == "requested-chat"
        assert shell.settings.entry["selection"]["session_id"] == "requested-chat"
        # The open project held one view lease, released when the shell exited.
        assert leases and leases[-1][0] == "DELETE"
        assert {path for _method, path in leases} == {leases[-1][1]}
        assert shell.view_lease.task is None

    asyncio.run(run())


@pytest.mark.parametrize("backend", ["provider", "harness"])
def test_approval_resume_uses_exact_turn_backend_instead_of_cached_chat(
    tmp_path, backend
):
    streams = []
    decided = False
    pending_id = "selected-turn"

    def handler(request):
        nonlocal decided
        path = request.url.path
        if path.endswith("/state"):
            return response(
                {
                    "turn_id": "selected-turn",
                    "pending": [
                        {
                            "id": "approval-a",
                            "turn_id": "selected-turn",
                            "kind": "approval",
                            "text": "Review the requested action",
                        }
                    ],
                }
            )
        if path == "/api/v1/approvals/approval-a":
            return response(
                {
                    "id": "approval-a",
                    "chat_session_id": "chat-a",
                    "status": "approved" if decided else "pending",
                    "exact_request": {"action": "synthetic"},
                }
            )
        if path == "/api/v1/chat/sessions/chat-a/pending-turn":
            return response(
                {
                    "id": pending_id,
                    "session_id": "chat-a",
                    "harness_turn_id": "vendor-turn" if backend == "harness" else None,
                }
            )
        if path.endswith("/decision"):
            assert json.loads(request.content) == {"decision": "approve"}
            decided = True
            return response({})
        if path.startswith("/api/v1/chat/turns/"):
            streams.append((request.method, path))
            return httpx.Response(
                200,
                content=frame("started", turn_id="selected-turn", sequence=1)
                + frame("done", message={"content": "Saved answer"}, sequence=2),
            )
        if path == "/api/v1/chat/sessions/chat-a/subagents":
            return response({"session_id": "chat-a", "subagents": []})
        pytest.fail(f"Unexpected approval request: {request.method} {path}")

    async def run():
        nonlocal decided, pending_id
        shell = make_shell(
            tmp_path, handler, ui=UI(choices=["main:approval-a", "approve"])
        )
        shell.current().session["backend"] = (
            "provider" if backend == "harness" else "harness"
        )
        draft = Draft(text="Next unsent turn")
        shell.current().draft = draft
        await workflows.approvals(shell, [])
        await shell.stream_task
        assert streams == [
            (
                "POST" if backend == "provider" else "GET",
                "/api/v1/chat/turns/selected-turn/"
                + ("resume" if backend == "provider" else "events"),
            )
        ]
        assert shell.current().draft is draft
        decided = False
        pending_id = "newer-turn"
        shell.ui = UI(choices=["main:approval-a"])
        with pytest.raises(ClientError, match="pending turn changed"):
            await workflows.approvals(shell, [])
        assert not decided
        await shell.api.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "health,accepted",
    [
        ({"terminal_client_protocol": 1}, True),
        ({"api_version": "v1", "api_ready": True}, True),
        ({"api_version": "v1", "api_ready": False}, False),
        (
            {"api_version": "v1", "api_ready": True, "terminal_client_protocol": 2},
            False,
        ),
        ({"api_version": "v1"}, False),
        (
            {"api_version": "v1", "api_ready": True, "terminal_client_protocol": None},
            False,
        ),
        ({"api_version": "v1", "api_ready": "true"}, False),
    ],
)
def test_connect_accepts_ready_supervisor_and_legacy_health(
    tmp_path, monkeypatch, health, accepted
):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return response(health)

    async def run():
        shell = make_shell(tmp_path, handler)
        api = shell.api
        monkeypatch.setattr("nebula.terminal.shell.AsyncApi", lambda settings: api)
        if accepted:
            await shell.connect(CORE)
            assert shell.view is None
        else:
            prior = shell.view
            with pytest.raises(
                ClientError,
                match="API is not ready"
                if health.get("api_ready") is False
                else "protocol 1",
            ):
                await shell.connect(CORE)
            assert shell.view is prior
        assert calls == ["/api/v1/health"]
        await shell.api.close()

    asyncio.run(run())


@pytest.mark.parametrize("status", [404, 409, 503])
def test_restore_scopes_missing_chat_and_only_recovers_missing_selection(
    tmp_path, status
):
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path))
        if request.url.path.endswith("engagements/project-a"):
            return response(PROJECT)
        assert request.url.params["engagement_id"] == "project-a"
        return response({"detail": "unavailable"}, status=status)

    async def run():
        shell = make_shell(tmp_path, handler)
        shell.settings.entry["selection"] = {
            "project_id": "project-a",
            "session_id": "missing-chat",
        }
        recovered = []

        async def connect(*args):
            pass

        async def select_project(*args, **kwargs):
            recovered.append(True)
            raise CancelledInput()

        shell.connect = connect
        shell.select_project = select_project
        if status == 503:
            with pytest.raises(ApiError):
                await shell.run()
            assert not recovered
        else:
            await shell.run()
            assert recovered == [True]
            assert any(
                "remembered conversation is unavailable" in line
                for line in shell.ui.output
            )
        assert all(method == "GET" for method, path in calls)
        assert len(calls) == 2

    asyncio.run(run())


def _saved_receipt():
    return httpx.Response(
        202,
        json={
            "state": "accepted",
            "receipt": {"command_id": "command-a", "project_id": "project-a"},
            "detail": "Saved; waiting for its execution owner",
        },
        headers={"X-Nebula-Command-Id": "command-a", "Retry-After": "1"},
    )


def test_saved_first_message_is_not_reported_lost_while_core_starts_it(
    tmp_path, monkeypatch
):
    seen = []
    waiting = iter([True, False])

    def handler(request):
        seen.append((request.method, request.url.path))
        if request.method == "POST":
            return _saved_receipt()
        if next(waiting):
            return httpx.Response(
                202, json={"state": "queued", "command_id": "command-a"}
            )
        return httpx.Response(
            200,
            content=frame("started", session_id="chat-a", turn_id="turn-a", sequence=1)
            + frame("delta", delta="Saved answer", sequence=2)
            + frame("done", message={"content": "Saved answer"}, sequence=3),
        )

    async def no_wait(*args):
        return None

    monkeypatch.setattr("nebula.terminal.transport.asyncio.sleep", no_wait)

    async def run():
        shell = make_shell(tmp_path, handler, saved=False)
        view = shell.current()
        view.draft.text = "Hello on a cold project"
        view.pending_draft, view.draft = view.draft, Draft()
        await shell.stream(view, "POST", "chat/completions", {"backend": "provider"})
        assert view.session_id == "chat-a"
        assert not view.uncertain and view.receipt is None
        assert view.draft == Draft() and view.pending_draft is None
        assert not any("Connection lost" in line for line in shell.ui.output)
        assert "Response complete." in shell.ui.output
        assert [method for method, _ in seen] == ["POST", "GET", "GET"]
        await shell.api.close()

    asyncio.run(run())


def test_unstarted_saved_message_blocks_duplicates_and_follow_attaches(
    tmp_path, monkeypatch
):
    seen = []
    bound = {"value": False}

    def handler(request):
        seen.append((request.method, request.url.path))
        path = request.url.path.removeprefix("/api/v1/")
        if request.method == "POST":
            return _saved_receipt()
        if path == "runtime/requests/command-a/response":
            return httpx.Response(
                202, json={"state": "queued", "command_id": "command-a"}
            )
        if path == "runtime/requests/command-a":
            return httpx.Response(
                200,
                json={
                    "command_id": "command-a",
                    "project_id": "project-a",
                    "state": "running" if bound["value"] else "queued",
                    **(
                        {"turn_id": "turn-a", "session_id": "chat-a"}
                        if bound["value"]
                        else {}
                    ),
                },
            )
        if path == "chat-sessions/chat-a":
            return httpx.Response(200, json=SESSION)
        if path == "chat/sessions/chat-a/state":
            return httpx.Response(
                200,
                json={
                    "session_id": "chat-a",
                    "turn_id": "turn-a",
                    "busy": True,
                    "pending": [],
                    "actions": ["stop"],
                    "detail": "Working",
                },
            )
        if path == "chat/turns/turn-a/events":
            return httpx.Response(
                200, content=frame("done", message={"content": "late"}, sequence=4)
            )
        pytest.fail(path)

    async def no_wait(*args):
        return None

    monkeypatch.setattr("nebula.terminal.transport.asyncio.sleep", no_wait)

    async def run():
        shell = make_shell(tmp_path, handler, saved=False)
        shell.api.receipt_wait = 0
        view = shell.current()
        view.draft.text = "Hello on a cold project"
        view.pending_draft, view.draft = view.draft, Draft()
        await shell.stream(view, "POST", "chat/completions", {"backend": "provider"})
        assert view.receipt == "command-a" and view.session is None
        assert not view.uncertain and view.draft == Draft()
        assert any("has not started it yet" in line for line in shell.ui.output)
        assert not any("Connection lost" in line for line in shell.ui.output)
        assert "follow" in shell.available_commands()
        with pytest.raises(ClientError, match="/follow attaches"):
            await shell.send("Hello on a cold project")
        assert view.draft.text == "Hello on a cold project"
        status = await shell.state()
        assert status["busy"] and "waiting for its execution owner" in status["detail"]
        bound["value"] = True
        await shell.follow()
        await shell.stream_task
        assert view.session_id == "chat-a" and view.receipt is None
        assert [method for method, _ in seen].count("POST") == 1
        assert ("GET", "/api/v1/chat/turns/turn-a/events") in seen
        await shell.api.close()

    asyncio.run(run())


def test_queued_turn_shows_core_reason_with_its_position(tmp_path):
    class FeedbackUI(UI):
        def activity(self, value):
            self.output.append("Activity: " + value)

    reason = "Waiting for host pressure: CPU use (82% >= 80%)"

    def handler(_request):
        return httpx.Response(
            200,
            content=frame(
                "queued", turn_id="turn-a", queue_position=1, detail=reason, sequence=1
            )
            + frame("done", turn_id="turn-a", message={"content": "ok"}, sequence=2),
        )

    async def run():
        ui = FeedbackUI()
        shell = make_shell(tmp_path, handler, ui=ui)
        await shell.stream(shell.current(), "GET", "chat/turns/turn-a/events")
        assert f"Activity: Queued at position 1: {reason}" in ui.output
        await shell.api.close()

    asyncio.run(run())
