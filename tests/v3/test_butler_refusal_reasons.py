"""Butler's tools tell it why Core refused, not only that the call failed.

Core's refusals on Butler's own surface were shown as "The tool could not
complete." Butler then guessed, retried unchanged, or gave up on work it was
allowed to do. Other agents' tools keep the opaque envelope.
"""

from __future__ import annotations

import json

import pytest

from nebula.v3.domain import RiskClass
from nebula.v3.storage import ConflictError, NotFoundError
from nebula.v3.tool_failures import tool_failure
from nebula.v3.tools import ToolSpec


def _spec(name: str) -> ToolSpec:
    return ToolSpec(
        name=name,
        description="A tool.",
        input_schema={"type": "object", "additionalProperties": True},
        output_schema={"type": "object", "additionalProperties": True},
        risk_class=RiskClass.WORKSPACE_WRITE,
    )


def _raised(error: BaseException) -> BaseException:
    """``error`` as Core code raises it: its innermost frame is in nebula/v3."""

    try:
        exec(compile("raise error", "src/nebula/v3/refusal_site.py", "exec"), {"error": error})
    except BaseException as caught:  # noqa: BLE001
        return caught
    raise AssertionError("not raised")


@pytest.mark.parametrize(
    "error",
    [
        ValueError("choose an assistant chat from this project's work roster"),
        PermissionError("Butler cannot waive a must-do"),
        NotFoundError("work_items entity not found: 951b760e"),
        ConflictError("only a running goal can be blocked"),
    ],
)
def test_butler_tools_show_cores_refusal_reason(error):
    failure = tool_failure(
        _spec("nebula.capabilities.change"), {}, _raised(error), phase="execution"
    )
    assert f"Core's reason: {error}" in failure["problem"]


def test_other_agents_tools_and_library_errors_stay_opaque():
    error = _raised(ValueError("private detail from somewhere"))
    failure = tool_failure(_spec("workspace.write"), {}, error, phase="execution")
    assert "private detail" not in json.dumps(failure)
    failure = tool_failure(_spec("nebula.settings.update"), {}, error, phase="execution")
    assert "private detail" not in json.dumps(failure)
    # Raised inside a library, not by Nebula code: not shown.
    try:
        json.loads("{not json")
    except ValueError as library:
        failure = tool_failure(
            _spec("nebula.work.chat"), {}, library, phase="execution"
        )
    assert "Core's reason" not in failure["problem"]


def test_a_shown_reason_is_redacted_and_bounded():
    secret = "sk-" + "a" * 48
    error = _raised(ValueError(f"refused for key {secret} " + "x" * 2000))
    failure = tool_failure(
        _spec("nebula.global.work_change"), {}, error, phase="execution"
    )
    assert secret not in failure["problem"]
    assert len(failure["problem"]) < 700


def test_an_error_from_a_builtin_called_in_core_is_not_shown():
    # int() raised it, not a Core raise; its message echoes the value.
    try:
        exec(compile("int(value)", "src/nebula/v3/refusal_site.py", "exec"), {"value": "stored-secret-ish"})
    except ValueError as error:
        failure = tool_failure(
            _spec("nebula.capabilities.change"), {}, error, phase="execution"
        )
    assert "stored-secret-ish" not in json.dumps(failure)


def test_a_remote_change_shows_only_a_refusal_core_raised():
    from nebula.v3.runtime_butler_actions import raise_failed_change

    # The target worker hit a database error: its text stays in diagnostics.
    with pytest.raises(ValueError) as opaque:
        raise_failed_change(
            "Apple", {"detail": "(sqlalchemy.exc.IntegrityError) [parameters: ('private',)]"}
        )
    failure = tool_failure(
        _spec("nebula.global.work_change"), {}, opaque.value, phase="execution"
    )
    assert "private" not in json.dumps(failure)
    # A refusal the target raised itself arrives with its reason.
    with pytest.raises(ValueError) as refused:
        raise_failed_change(
            "Apple", {"detail": "x", "model_reason": "Restore the project before Butler changes it"}
        )
    failure = tool_failure(
        _spec("nebula.global.work_change"), {}, refused.value, phase="execution"
    )
    assert "Restore the project before Butler changes it" in failure["problem"]


def test_work_tools_show_an_api_refusal_only_when_core_marked_it_safe():
    import asyncio

    import httpx

    from nebula.v3.control_assistant_work import ControlAssistantWork

    def run(response: httpx.Response) -> dict:
        work = ControlAssistantWork.__new__(ControlAssistantWork)
        work.token = "t"  # type: ignore[attr-defined]

        async def app(scope, receive, send):  # pragma: no cover - replaced
            raise AssertionError

        work.app = app  # type: ignore[attr-defined]

        class _Client:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            async def request(self, *args, **kwargs):
                return response

        original = httpx.AsyncClient
        httpx.AsyncClient = _Client  # type: ignore[misc]
        try:
            asyncio.run(work._request("POST", "/x", {}))
        except ValueError as error:
            return tool_failure(_spec("nebula.work.goal_action"), {}, error, phase="execution")
        finally:
            httpx.AsyncClient = original  # type: ignore[misc]
        raise AssertionError("no error")

    marked = run(
        httpx.Response(
            422,
            json={"detail": "provide at least one goal field to change"},
            headers={"X-Nebula-Model-Safe": "1"},
        )
    )
    assert "provide at least one goal field to change" in marked["problem"]
    unmarked = run(httpx.Response(422, json={"detail": "'/home/x/secret' is not in the subpath"}))
    assert "secret" not in json.dumps(unmarked)
