"""A harness session created without tools is replaced once its chat turns them on."""

import pytest

from nebula.v3.domain import HarnessNativeCapabilities, HarnessSession
from nebula.v3.harnesses import _session_created_without_tools
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)


def _session(**metadata):
    return HarnessSession(
        engagement_id="project",
        harness_profile_id="profile",
        external_session_id="external",
        model="model",
        metadata=metadata,
    )


OFF = HarnessNativeCapabilities().model_dump(mode="json")
HOST = HarnessNativeCapabilities(workspace_access="write", shell=True).model_dump(
    mode="json"
)


def test_recorded_choice_decides():
    assert _session_created_without_tools(_session(tools_enabled=False))
    assert not _session_created_without_tools(
        _session(tools_enabled=True, native_capabilities=OFF)
    )


def test_legacy_session_created_without_tools_is_recognized():
    # The live shape: Host mode, every native capability off, and a command
    # runtime that was never resolved (no unavailable detail).
    assert _session_created_without_tools(
        _session(
            execution_mode="host",
            native_capabilities=OFF,
            command_runtime_enabled=False,
        )
    )


def test_sessions_that_withhold_tools_on_purpose_are_kept():
    for marker in (
        {"control_assistant": True},
        {"butler_recovery_case_id": "case"},
        {"core_guarded_tools": True},
        {"analysis_only": True},
    ):
        assert not _session_created_without_tools(
            _session(
                native_capabilities=OFF, command_runtime_enabled=False, **marker
            )
        )


def test_tooled_or_unavailable_sessions_are_not_rebuilt():
    assert not _session_created_without_tools(
        _session(native_capabilities=HOST, command_runtime_enabled=True)
    )
    # Tools were requested but the runtime was unavailable: a rebuild would
    # not help, and the next gateway build retries it already.
    assert not _session_created_without_tools(
        _session(
            native_capabilities=OFF,
            command_runtime_enabled=False,
            command_runtime_unavailable={"detail": "not prepared"},
        )
    )


async def _freeze_off(store, chat_id, *, chat_tools):
    from nebula.v3.domain import ChatSession

    chat = await store.get(ChatSession, chat_id)
    session = await store.get(HarnessSession, chat.harness_session_id)
    metadata = {
        **session.metadata,
        "native_capabilities": OFF,
        "command_runtime_enabled": False,
    }
    metadata.pop("tools_enabled", None)
    metadata.pop("command_runtime_unavailable", None)
    await store.update(
        HarnessSession,
        session.id,
        {"metadata": metadata},
        expected_revision=session.revision,
    )
    await store.update(
        ChatSession,
        chat.id,
        {"metadata": {**chat.metadata, "tools_enabled": chat_tools}},
        expected_revision=chat.revision,
    )
    return session.id


async def _turn(runtime, project, harness, prompt, chat_id=None):
    chat, _, turn = await runtime.prepare_chat(
        engagement_id=project.id,
        profile_id=harness.id,
        model=None,
        prompt=prompt,
        chat_session_id=chat_id,
        harness_session_id=None,
        mcp_server_ids=[],
    )
    await (await runtime.start_chat_turn(turn.id))
    return chat


@pytest.mark.anyio
async def test_turning_tools_on_replaces_a_session_frozen_without_them(tmp_path):
    from nebula.v3.domain import ChatSession
    from tests.v3.test_harness_provider_subagents import _setup

    store, project, harness, chat_service, _, runtime = await _setup(tmp_path)
    try:
        chat = await _turn(runtime, project, harness, "First.")
        # Tools still off on the chat: the session is kept as created.
        frozen = await _freeze_off(store, chat.id, chat_tools=False)
        await _turn(runtime, project, harness, "Second.", chat.id)
        assert (await store.get(ChatSession, chat.id)).harness_session_id == frozen

        # The operator (or Butler) turns tools on: the next turn gets a new
        # session created with tools.
        frozen = await _freeze_off(store, chat.id, chat_tools=True)
        await _turn(runtime, project, harness, "Third.", chat.id)
        chat = await store.get(ChatSession, chat.id)
        assert chat.harness_session_id != frozen
        assert chat.metadata["harness_session_rollovers"][-1]["reason"] == (
            "assistant_settings_changed"
        )
        replacement = await store.get(HarnessSession, chat.harness_session_id)
        assert replacement.metadata["tools_enabled"] is True
        assert not _session_created_without_tools(replacement)
    finally:
        await chat_service.shutdown()
