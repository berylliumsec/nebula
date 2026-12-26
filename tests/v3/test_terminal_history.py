from __future__ import annotations
from tests.v3.async_test_support import (
    inspect_database,
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import base64
import hashlib
import json
import os
import zipfile
from datetime import datetime, timedelta, timezone

import pytest
from tests.v3.async_test_support import AsyncTestClient as TestClient
from sqlalchemy.exc import IntegrityError

from nebula.v3.api import create_app
from nebula.v3 import terminal_history
from nebula.v3.artifacts import ArtifactStore
from nebula.v3.database import Database
from nebula.v3.domain import Artifact, Engagement
from nebula.v3.exporter import export_engagement
from nebula.v3.storage import NebulaStore, NotFoundError
from nebula.v3.terminal_history import (
    CapturedTerminalCommand,
    Osc633CommandParser,
    TerminalAuditImmutableError,
    TerminalCommandHistory,
    TerminalRecordingPolicy,
    TerminalRecordingToolsConflict,
    TerminalRecordingToolsUpdate,
    command_executables,
)


class MutableClock:
    def __init__(self, current: datetime) -> None:
        self.current = current

    def __call__(self) -> datetime:
        return self.current


@pytest.fixture
async def command_history(tmp_path):
    database = Database(tmp_path / "history.db")
    store = NebulaStore(database)
    project = await store.create(Engagement(name="Command history"))
    clock = MutableClock(datetime(2026, 1, 3, tzinfo=timezone.utc))
    try:
        yield (
            TerminalCommandHistory(
                database,
                store=store,
                artifact_store=ArtifactStore(tmp_path / "artifacts"),
                clock=clock,
            ),
            project,
        )
    finally:
        (await database.dispose())


async def test_history_is_default_on_exact_searchable_and_paginated(command_history):
    history, project = command_history
    first = await history.record(
        engagement_id=project.id,
        session_id="terminal-1",
        command="  printf 'one_%'  \n",
        cwd="/workspace/first dir",
        exit_code=7,
        occurred_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    second = await history.record(
        engagement_id=project.id,
        session_id="terminal-1",
        command="whoami",
        cwd="/workspace",
        exit_code=0,
        occurred_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
    )

    assert first is not None
    assert second is not None
    assert first.command == "  printf 'one_%'  \n"
    assert first.cwd == "/workspace/first dir"
    status = await history.status(project.id)
    assert status.enabled is True
    assert status.capture_mode == "selected_tools"
    assert status.record_count == 2
    assert status.retention_days is None
    assert status.max_records is None

    page = await history.list(project.id, limit=1)
    assert [record.command for record in page.records] == ["whoami"]
    assert page.total == 2
    assert page.next_offset == 1
    next_page = await history.list(project.id, offset=page.next_offset, limit=1)
    assert [record.command for record in next_page.records] == ["  printf 'one_%'  \n"]
    assert next_page.next_offset is None
    assert (await history.list(project.id, search="ONE_%")).records == [first]


async def test_audit_cannot_be_disabled_or_cleared(command_history):
    history, project = command_history
    assert await history.record(
        engagement_id=project.id,
        session_id="terminal-1",
        command="pwd",
        cwd="/workspace",
        exit_code=0,
    )

    with pytest.raises(TerminalAuditImmutableError):
        (await history.set_enabled(project.id, enabled=False))
    with pytest.raises(TerminalAuditImmutableError):
        (await history.clear(project.id))
    assert [record.command for record in (await history.list(project.id)).records] == [
        "pwd"
    ]
    assert (await history.set_enabled(project.id, enabled=True)).enabled is True


async def test_recording_tool_preferences_overlay_verified_image_defaults(
    command_history,
):
    history, project = command_history
    image = "sha256:" + "a" * 64
    manifest = "b" * 64
    history.register_tool_inventory(
        runtime_image_digest=image,
        manifest_sha256=manifest,
        default_tools=["hashcat", "nmap"],
    )

    initial = await history.recording_tools(project.id)
    assert initial.default_tools == ["hashcat", "nmap"]
    assert initial.effective_tools == ["hashcat", "nmap"]
    updated = await history.update_recording_tools(
        project.id,
        TerminalRecordingToolsUpdate(
            custom_tools=["custom-scanner"],
            disabled_tools=["nmap"],
            expected_revision=0,
            expected_manifest_sha256=manifest,
        ),
        actor_id="operator-1",
    )
    assert updated.revision == 1
    assert updated.effective_tools == ["custom-scanner", "hashcat"]
    policy = await history.recording_policy(
        project.id,
        runtime_image_digest=image,
        manifest_sha256=manifest,
        default_tools=["hashcat", "nmap", "new-kali-tool"],
    )
    assert policy.effective_tools == frozenset(
        {"custom-scanner", "hashcat", "new-kali-tool"}
    )
    policy_events = await history.store.replay_operation_events(
        f"terminal-recording-policy:{project.id}"
    )
    assert policy_events[-1].event_type == "terminal.recording_policy.updated"
    assert policy_events[-1].actor_id == "operator-1"
    assert policy_events[-1].payload["revision"] == 1
    with pytest.raises(TerminalRecordingToolsConflict):
        (
            await history.update_recording_tools(
                project.id,
                TerminalRecordingToolsUpdate(
                    custom_tools=[],
                    disabled_tools=[],
                    expected_revision=0,
                    expected_manifest_sha256=manifest,
                ),
                actor_id="operator-1",
            )
        )


async def test_unselected_command_retains_metadata_without_output_artifacts(tmp_path):
    database = Database(tmp_path / "selective.db")
    store = NebulaStore(database)
    project = await store.create(Engagement(name="Selective terminal audit"))
    artifacts = ArtifactStore(tmp_path / "artifacts")
    history = TerminalCommandHistory(database, store=store, artifact_store=artifacts)
    now = datetime.now(timezone.utc)
    output = b"must not become durable"
    record = await history.record_capture(
        engagement_id=project.id,
        session_id="terminal-selective",
        operator_id="operator-1",
        capture=CapturedTerminalCommand(
            shell_sequence="2",
            command="ls -la",
            cwd="/workspace",
            status="completed",
            exit_code=0,
            started_at=now,
            completed_at=now,
            output=output,
            observed_output_bytes=len(output),
            output_sha256=hashlib.sha256(output).hexdigest(),
            output_truncated=False,
            capture_decision="not_selected",
            recording_policy_revision=3,
            runtime_image_digest="sha256:" + "c" * 64,
        ),
    )

    assert record.capture_decision == "not_selected"
    assert record.raw_output_available is False
    assert record.output_sha256 is None
    assert record.observed_output_bytes == 0
    assert (await store.list_entities(Artifact)) == []
    events = await store.replay_operation_events("terminal-selective")
    assert events[-1].payload["capture_decision"] == "not_selected"
    assert (await history.status(project.id)).metadata_only_count == 1
    (await database.dispose())


async def test_audit_records_have_project_lifetime_without_age_or_count_pruning(
    tmp_path,
):
    clock = MutableClock(datetime(2026, 1, 1, tzinfo=timezone.utc))
    database = Database(tmp_path / "retention.db")
    store = NebulaStore(database)
    project = await store.create(Engagement(name="Bounded history"))
    history = TerminalCommandHistory(
        database,
        max_records=3,
        retention_days=90,
        clock=clock,
    )
    try:
        for index in range(4):
            clock.current = datetime(2026, 1, index + 1, tzinfo=timezone.utc)
            (
                await history.record(
                    engagement_id=project.id,
                    session_id="terminal-retention",
                    command=f"command-{index}",
                    cwd="/workspace",
                    exit_code=index,
                )
            )

        assert [
            record.command for record in (await history.list(project.id)).records
        ] == [
            "command-3",
            "command-2",
            "command-1",
            "command-0",
        ]
        clock.current += timedelta(days=91)
        assert (await history.status(project.id)).record_count == 4
        retained = await history.record(
            engagement_id=project.id,
            session_id="terminal-retention",
            command="already-expired",
            cwd="/workspace",
            exit_code=0,
            occurred_at=clock.current - timedelta(days=91),
        )
        assert retained.status == "legacy_metadata_only"
        assert (await history.status(project.id)).record_count == 5
    finally:
        (await database.dispose())


async def test_history_requires_a_real_project_and_cascades_on_delete(tmp_path):
    database = Database(tmp_path / "projects.db")
    store = NebulaStore(database)
    project = await store.create(Engagement(name="Deleted project"))
    history = TerminalCommandHistory(database)
    (
        await history.record(
            engagement_id=project.id,
            session_id="terminal-1",
            command="hostname",
            cwd="/workspace",
            exit_code=0,
        )
    )
    (await store.delete(Engagement, project.id, expected_revision=project.revision))

    async with database.engine.connect() as connection:
        count = (
            await connection.exec_driver_sql(
                "SELECT count(*) FROM terminal_command_records"
            )
        ).scalar_one()
    assert count == 0
    with pytest.raises(NotFoundError):
        (await history.status(project.id))
    (await database.dispose())


async def test_terminal_audit_and_raw_result_are_in_sensitive_engagement_exports(
    tmp_path,
):
    database = Database(tmp_path / "export.db")
    store = NebulaStore(database)
    project = await store.create(Engagement(name="Local-only history"))
    artifacts = ArtifactStore(tmp_path / "artifacts")
    secret_command = "printf terminal-audit-exported"
    output = b"password=exported-secret-value\n"
    now = datetime.now(timezone.utc)
    (
        await TerminalCommandHistory(
            database, store=store, artifact_store=artifacts
        ).record_capture(
            engagement_id=project.id,
            session_id="terminal-export",
            operator_id="system",
            capture=CapturedTerminalCommand(
                shell_sequence="2",
                command=secret_command,
                cwd="/workspace",
                status="completed",
                exit_code=0,
                started_at=now,
                completed_at=now,
                output=output,
                observed_output_bytes=len(output),
                output_sha256=hashlib.sha256(output).hexdigest(),
                output_truncated=False,
            ),
        )
    )
    destination = tmp_path / "project.nebula.zip"
    (
        await export_engagement(
            engagement_id=project.id,
            destination=destination,
            store=store,
            artifact_store=artifacts,
        )
    )

    with zipfile.ZipFile(destination) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["format_version"] == 3
        assert manifest["terminal_command_count"] == 1
        records = json.loads(archive.read("terminal_commands.json"))
        assert records[0]["command"] == secret_command
        assert output in [archive.read(name) for name in archive.namelist()]
    (await database.dispose())


def _osc_frame(
    command: str,
    *,
    cwd: str = "/workspace",
    exit_code: int = 0,
    terminator: bytes = b"\x07",
) -> bytes:
    encoded_cwd = base64.b64encode(cwd.encode())
    encoded_command = base64.b64encode(command.encode())
    return (
        b"\x1b]633;NebulaCommand;"
        + str(exit_code).encode()
        + b";"
        + encoded_cwd
        + b";"
        + encoded_command
        + terminator
    )


def _audit_frame(kind: str, nonce: str, sequence: str, *parts: bytes) -> bytes:
    return (
        f"\x1b]633;NebulaCommand{kind};{nonce};{sequence};".encode()
        + b";".join(parts)
        + b"\x07"
    )


def test_nonce_bound_frames_capture_only_command_result_and_detect_truncation():
    nonce = "terminalauditnonce123"
    clock = MutableClock(datetime(2026, 7, 14, 12, 0, tzinfo=timezone.utc))
    parser = Osc633CommandParser(nonce=nonce, max_output_bytes=4, clock=clock)
    start = _audit_frame(
        "Start",
        nonce,
        "8",
        base64.b64encode(b"/workspace"),
        base64.b64encode(b"printf result"),
    )
    end = _audit_frame("End", nonce, "8", b"3")
    spoofed = _audit_frame(
        "Start",
        "differentnonce123",
        "9",
        base64.b64encode(b"/"),
        base64.b64encode(b"whoami"),
    )

    first = parser.feed(b"prompt$ printf result\r\n" + start + b"abcdef")
    clock.current += timedelta(seconds=2)
    second = parser.feed(end + b"prompt$ " + spoofed)

    assert len(second.captures) == 1
    capture = second.captures[0]
    assert capture.command == "printf result"
    assert capture.cwd == "/workspace"
    assert capture.exit_code == 3
    assert capture.output == b"abcd"
    assert capture.observed_output_bytes == 6
    assert capture.output_truncated is True
    assert capture.output_sha256 == hashlib.sha256(b"abcdef").hexdigest()
    assert capture.completed_at - capture.started_at == timedelta(seconds=2)
    assert first.passthrough.startswith(b"prompt$ printf result")
    assert spoofed in second.passthrough


def test_exec_frames_select_only_tools_that_actually_run():
    nonce = "terminalselective123"
    parser = Osc633CommandParser(
        nonce=nonce,
        policy_provider=lambda: TerminalRecordingPolicy(
            revision=4,
            effective_tools=frozenset({"nmap"}),
            runtime_image_digest="sha256:" + "a" * 64,
            manifest_sha256="b" * 64,
        ),
    )
    start = _audit_frame(
        "Start",
        nonce,
        "12",
        base64.b64encode(b"/workspace"),
        base64.b64encode(b"printf before; false && nmap; /usr/bin/nmap --version"),
    )
    printf_exec = _audit_frame("Exec", nonce, "11", base64.b64encode(b"printf before"))
    nmap_exec = _audit_frame(
        "Exec", nonce, "11", base64.b64encode(b"/usr/bin/nmap --version")
    )
    end = _audit_frame("End", nonce, "12", b"0", b"1")

    result = parser.feed(
        start + printf_exec + b"before\n" + nmap_exec + b"Nmap 7" + end
    )

    assert len(result.captures) == 1
    capture = result.captures[0]
    assert capture.capture_decision == "selected_tool"
    assert capture.matched_tools == ("nmap",)
    assert capture.output == b"before\nNmap 7"
    assert capture.recording_policy_revision == 4


@pytest.mark.parametrize(
    ("command", "executables"),
    [
        ("TARGET=host /usr/bin/nmap -sT", ("nmap",)),
        ("command env MODE=safe /usr/bin/nmap --version", ("command", "env", "nmap")),
        ("sudo -u root -- /usr/bin/nmap", ("sudo", "nmap")),
        ("timeout --signal=TERM 5 nmap", ("timeout", "nmap")),
        ("nice -n 5 stdbuf -oL nohup nmap", ("nice", "stdbuf", "nohup", "nmap")),
        ("printf data | nmap", ("printf",)),
    ],
)
def test_debug_simple_command_classifier_resolves_paths_assignments_and_wrappers(
    command, executables
):
    assert command_executables(command) == executables


def test_debug_simple_command_classifier_is_exact_and_case_sensitive():
    assert command_executables("/usr/bin/Nmap --version") == ("Nmap",)
    assert command_executables("my-nmap-wrapper") == ("my-nmap-wrapper",)
    with pytest.raises(ValueError, match="could not be classified"):
        command_executables("'nmap unterminated")


@pytest.mark.parametrize(
    ("command", "executables"),
    [
        ("nmap -iL - <<EOF\n# it's lab\nhost\nEOF", ("nmap",)),
        ("nmap --script-args $'note=don\\'t' host", ("nmap",)),
        ("'nmap' 'unterminated", ("nmap",)),
        ("n'ma'p>out", ("nmap",)),
        ('NOW=$(date \'+%H )\') NOTE="a $(echo "b c")" nmap host', ("nmap",)),
        ("sudo -u $(id -un) nmap", ("sudo", "nmap")),
        ("sudo \\\n  nmap host", ("sudo", "nmap")),
        ("sudo --user root nmap", ("sudo", "nmap")),
        ("sudo --user=root -nU bob nmap", ("sudo", "nmap")),
        ("sudo -uroot --chdir /srv nmap", ("sudo", "nmap")),
        ("nice --adjustment 5 nmap", ("nice", "nmap")),
        ("nice --adj 5 nmap", ("nice", "nmap")),
        ("nice -5 nmap", ("nice", "nmap")),
        ("exec -a name nmap", ("exec", "nmap")),
        ("exec -cla name nmap", ("exec", "nmap")),
        ("time -f %e -o log nmap", ("time", "nmap")),
        ("time -p nmap", ("time", "nmap")),
        ("timeout -k 5 -sKILL 9 nmap", ("timeout", "nmap")),
        ("stdbuf --output L nmap", ("stdbuf", "nmap")),
        ("env - -u HOME A=1 nmap", ("env", "nmap")),
        ("env -S 'A=1 nmap -sV' host", ("env", "nmap")),
        ("sudo", ("sudo",)),
        ("2>/dev/null", ()),
        ("(nmap)", ()),
    ],
)
def test_debug_simple_command_classifier_stops_at_the_executable(command, executables):
    assert command_executables(command) == executables


def test_recording_policy_is_snapshotted_until_the_next_top_level_command():
    nonce = "terminalpolicysnapshot"
    current = {
        "policy": TerminalRecordingPolicy(
            revision=1,
            effective_tools=frozenset({"nmap"}),
            runtime_image_digest="sha256:" + "a" * 64,
            manifest_sha256="b" * 64,
        )
    }
    parser = Osc633CommandParser(
        nonce=nonce,
        policy_provider=lambda: current["policy"],
    )
    first_start = _audit_frame(
        "Start",
        nonce,
        "1",
        base64.b64encode(b"/workspace"),
        base64.b64encode(b"nmap --version"),
    )
    parser.feed(first_start)
    current["policy"] = TerminalRecordingPolicy(
        revision=2,
        effective_tools=frozenset(),
        runtime_image_digest="sha256:" + "a" * 64,
        manifest_sha256="b" * 64,
    )
    first = parser.feed(
        _audit_frame("Exec", nonce, "0", base64.b64encode(b"nmap --version"))
        + b"Nmap 7\n"
        + _audit_frame("End", nonce, "1", b"0", b"1")
    ).captures[0]
    second = parser.feed(
        _audit_frame(
            "Start",
            nonce,
            "2",
            base64.b64encode(b"/workspace"),
            base64.b64encode(b"nmap --version"),
        )
        + _audit_frame("Exec", nonce, "1", base64.b64encode(b"nmap --version"))
        + b"Nmap 7\n"
        + _audit_frame("End", nonce, "2", b"0", b"1")
    ).captures[0]

    assert (first.capture_decision, first.recording_policy_revision) == (
        "selected_tool",
        1,
    )
    assert (second.capture_decision, second.recording_policy_revision) == (
        "not_selected",
        2,
    )


async def test_classifier_integrity_failure_discards_provisional_output(tmp_path):
    database = Database(tmp_path / "classification-failure.db")
    store = NebulaStore(database)
    project = await store.create(Engagement(name="Classification failure"))
    artifacts = ArtifactStore(tmp_path / "artifacts")
    history = TerminalCommandHistory(database, store=store, artifact_store=artifacts)
    nonce = "terminalclassifierfail"
    parser = history.new_parser(
        nonce=nonce,
        engagement_id=project.id,
        session_id="classification-session",
        operator_id="operator-1",
        runtime_image_digest="sha256:" + "a" * 64,
        manifest_sha256="b" * 64,
        default_tools=("nmap",),
    )
    parsed = parser.feed(
        _audit_frame(
            "Start",
            nonce,
            "1",
            base64.b64encode(b"/workspace"),
            base64.b64encode(b"nmap --version"),
        )
        + _audit_frame("Exec", nonce, "0", base64.b64encode(b"nmap --version"))
        + b"provisional secret output"
        + _audit_frame("End", nonce, "1", b"0", b"0")
    )
    record = await history.record_capture(
        engagement_id=project.id,
        session_id="classification-session",
        operator_id="operator-1",
        capture=parsed.captures[0],
    )

    assert record.capture_decision == "classification_failed"
    assert record.raw_output_available is False
    assert record.observed_output_bytes == 0
    assert (await store.list_entities(Artifact)) == []
    assert (await history.status(project.id)).classification_failure_count == 1


async def test_restart_discards_spool_without_a_proven_selected_tool(tmp_path):
    store = NebulaStore(tmp_path / "unproven-recovery.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    project = await store.create(Engagement(name="Unproven spool recovery"))
    history = TerminalCommandHistory(
        store.database, store=store, artifact_store=artifacts
    )
    nonce = "terminalunproven123"
    parser = history.new_parser(
        nonce=nonce,
        engagement_id=project.id,
        session_id="unproven-session",
        operator_id="operator-1",
    )
    parser.feed(
        _audit_frame(
            "Start",
            nonce,
            "1",
            base64.b64encode(b"/workspace"),
            base64.b64encode(b"cat secret.txt"),
        )
        + b"must be discarded"
    )

    restarted = TerminalCommandHistory(
        store.database, store=store, artifact_store=artifacts
    )
    assert (await restarted.recover_spools()) == 1
    record = (await restarted.list(project.id)).records[0]
    assert record.capture_decision == "classification_failed"
    assert record.raw_output_available is False
    assert (await store.list_entities(Artifact)) == []
    assert list(restarted.spool_root.glob("*")) == []


def test_audit_parser_preserves_multiline_binary_results_and_async_output_boundaries():
    nonce = "terminalmixedoutput12"
    parser = Osc633CommandParser(nonce=nonce)
    command = "printf 'one\\n' |\n  tr a-z A-Z"
    start = _audit_frame(
        "Start",
        nonce,
        "21",
        base64.b64encode(b"/workspace/audit"),
        base64.b64encode(command.encode()),
    )
    end = _audit_frame("End", nonce, "21", b"130")
    result_bytes = b"\x1b[31mONE\x1b[0m\r\n\x00\xff"

    first = parser.feed(start[:17])
    second = parser.feed(start[17:] + result_bytes[:5])
    third = parser.feed(result_bytes[5:] + end + b"background result\r\nprompt$ ")

    assert first.passthrough == b""
    assert second.passthrough == result_bytes[:5]
    assert len(third.captures) == 1
    capture = third.captures[0]
    assert capture.command == command
    assert capture.cwd == "/workspace/audit"
    assert capture.exit_code == 130
    assert capture.output == result_bytes
    assert capture.output_sha256 == hashlib.sha256(result_bytes).hexdigest()
    assert third.passthrough == result_bytes[5:] + b"background result\r\nprompt$ "

    empty_start = _audit_frame(
        "Start",
        nonce,
        "22",
        base64.b64encode(b"/workspace"),
        base64.b64encode(b"true"),
    )
    empty_end = _audit_frame("End", nonce, "22", b"0")
    empty = parser.feed(empty_start + empty_end)
    assert empty.captures[0].output == b""
    assert empty.captures[0].output_sha256 == hashlib.sha256(b"").hexdigest()


def test_audit_parser_marks_a_missing_completion_frame_as_framing_loss():
    nonce = "terminalframingloss1"
    parser = Osc633CommandParser(nonce=nonce)
    first_start = _audit_frame(
        "Start",
        nonce,
        "31",
        base64.b64encode(b"/workspace"),
        base64.b64encode(b"unset PROMPT_COMMAND"),
    )
    second_start = _audit_frame(
        "Start",
        nonce,
        "32",
        base64.b64encode(b"/workspace"),
        base64.b64encode(b"whoami"),
    )

    parsed = parser.feed(first_start + b"hook changed\n" + second_start)

    assert len(parsed.captures) == 1
    assert parsed.captures[0].status == "framing_lost"
    assert parsed.captures[0].output == b"hook changed\n"
    assert "prior completion marker" in (parsed.captures[0].capture_error or "")


async def test_durable_spool_recovers_an_interrupted_command_after_core_restart(
    tmp_path,
):
    store = NebulaStore(tmp_path / "recovery.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    project = await store.create(Engagement(name="Spool recovery"))
    history = TerminalCommandHistory(
        store.database, store=store, artifact_store=artifacts
    )
    nonce = "terminalrecoverynonce12"
    parser = history.new_parser(
        nonce=nonce,
        engagement_id=project.id,
        session_id="interrupted-session",
        operator_id="system",
        runtime_image_digest="sha256:" + "a" * 64,
        manifest_sha256="b" * 64,
        default_tools=("long-running-scan",),
    )
    start = _audit_frame(
        "Start",
        nonce,
        "12",
        base64.b64encode(b"/workspace"),
        base64.b64encode(b"long-running-scan"),
    )
    executed = _audit_frame(
        "Exec",
        nonce,
        "12",
        base64.b64encode(b"long-running-scan"),
    )
    await parser.feed_async(start + executed + b"partial result\n")

    restarted = TerminalCommandHistory(
        store.database, store=store, artifact_store=artifacts
    )
    assert (await restarted.recover_spools()) == 1
    records = (await restarted.list(project.id)).records
    assert len(records) == 1
    assert records[0].status == "interrupted"
    assert (
        records[0].capture_error
        == "Core restarted before the command completion marker"
    )
    assert (await restarted.status(project.id)).degraded_count == 1
    assert (await restarted.output_bytes(project.id, records[0].id, raw=True))[
        0
    ] == b"partial result\n"
    assert list(restarted.spool_root.glob("*")) == []


async def test_spool_recovery_retains_full_stream_hash_after_capture_truncation(
    tmp_path,
):
    store = NebulaStore(tmp_path / "truncated-recovery.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    project = await store.create(Engagement(name="Truncated spool recovery"))
    history = TerminalCommandHistory(
        store.database, store=store, artifact_store=artifacts
    )
    assert history.spool_root is not None
    nonce = "terminaltruncate1234"
    parser = Osc633CommandParser(
        nonce=nonce,
        max_output_bytes=4,
        spool_root=history.spool_root,
        spool_context={
            "engagement_id": project.id,
            "session_id": "truncated-session",
            "operator_id": "operator-1",
        },
        policy_provider=lambda: TerminalRecordingPolicy(
            revision=1,
            effective_tools=frozenset({"printf"}),
            runtime_image_digest="sha256:" + "a" * 64,
            manifest_sha256="b" * 64,
        ),
    )
    start = _audit_frame(
        "Start",
        nonce,
        "18",
        base64.b64encode(b"/workspace"),
        base64.b64encode(b"printf abcdef"),
    )
    executed = _audit_frame(
        "Exec",
        nonce,
        "18",
        base64.b64encode(b"printf abcdef"),
    )
    parser.feed(start + executed + b"abcdef")

    restarted = TerminalCommandHistory(
        store.database, store=store, artifact_store=artifacts
    )
    assert (await restarted.recover_spools()) == 1
    record = (await restarted.list(project.id)).records[0]
    assert record.output_truncated is True
    assert record.observed_output_bytes == 6
    assert record.captured_output_bytes == 4
    assert record.output_sha256 == hashlib.sha256(b"abcdef").hexdigest()
    assert (await restarted.output_bytes(project.id, record.id, raw=True))[0] == b"abcd"


async def test_failed_spool_recovery_emits_one_visible_audit_gap(tmp_path):
    store = NebulaStore(tmp_path / "failed-recovery.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    project = await store.create(Engagement(name="Failed spool recovery"))
    history = TerminalCommandHistory(
        store.database, store=store, artifact_store=artifacts
    )
    nonce = "terminalbadspool123"
    parser = history.new_parser(
        nonce=nonce,
        engagement_id=project.id,
        session_id="failed-spool-session",
        operator_id="operator-1",
    )
    parser.feed(
        _audit_frame(
            "Start",
            nonce,
            "19",
            base64.b64encode(b"/workspace"),
            base64.b64encode(b"printf pending"),
        )
        + b"pending output"
    )
    assert history.spool_root is not None
    metadata_path = next(history.spool_root.glob("*.json"))
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata["output_sha256"] = "invalid"
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")

    restarted = TerminalCommandHistory(
        store.database, store=store, artifact_store=artifacts
    )
    assert (await restarted.recover_spools()) == 0
    assert (await restarted.recover_spools()) == 0
    assert (await restarted.status(project.id)).audit_gap_count == 1
    gaps = [
        event
        for event in (await store.replay_operation_events("failed-spool-session"))
        if event.event_type == "container_terminal.audit_gap"
    ]
    assert len(gaps) == 1
    assert gaps[0].payload["error"] == "spool_recovery_ValueError"


@pytest.mark.parametrize("terminator", [b"\x07", b"\x1b\\"])
def test_osc_parser_handles_every_two_chunk_boundary(terminator):
    frame = _osc_frame("printf 'snowman ☃'\nnext", exit_code=13, terminator=terminator)
    raw = b"output-before\r\n" + frame + b"prompt-after"

    for boundary in range(len(raw) + 1):
        parser = Osc633CommandParser()
        first = parser.feed(raw[:boundary])
        second = parser.feed(raw[boundary:])
        flushed = parser.flush()
        assert first.passthrough + second.passthrough + flushed.passthrough == (
            b"output-before\r\nprompt-after"
        )
        records = first.records + second.records + flushed.records
        assert len(records) == 1
        assert records[0].command == "printf 'snowman ☃'\nnext"
        assert records[0].cwd == "/workspace"
        assert records[0].exit_code == 13
        assert parser.pending_bytes == 0


def test_osc_parser_preserves_non_nebula_malformed_and_incomplete_bytes():
    ordinary = b"normal\x1b]633;Prompt;A\x07 bytes"
    malformed = b"\x1b]633;NebulaCommand;wat;@@@;@@@\x07"
    parser = Osc633CommandParser()
    result = parser.feed(ordinary + malformed + b"tail\x1b]633;Nebula")
    flushed = parser.flush()

    assert result.records == ()
    assert result.passthrough + flushed.passthrough == (
        ordinary + malformed + b"tail\x1b]633;Nebula"
    )


def test_osc_parser_buffer_is_bounded_and_legacy_models_do_not_contain_output():
    parser = Osc633CommandParser(max_frame_bytes=64)
    oversized = b"\x1b]633;NebulaCommand;0;" + b"A" * 100
    result = parser.feed(oversized)

    assert result.passthrough == oversized
    assert result.records == ()
    assert parser.pending_bytes == 0
    assert result.captures == ()


async def test_schema_contains_durable_audit_and_output_reference_columns(tmp_path):
    database = Database(tmp_path / "columns.db")
    columns = {
        column["name"]
        for column in (
            await inspect_database(database, "get_columns", "terminal_command_records")
        )
    }
    assert {
        "id",
        "engagement_id",
        "session_id",
        "command",
        "cwd",
        "exit_code",
        "occurred_at",
        "operator_id",
        "status",
        "started_at",
        "completed_at",
        "raw_output_artifact_id",
        "redacted_output_artifact_id",
        "output_sha256",
        "output_truncated",
    } <= columns
    (await database.dispose())


async def test_audit_health_counts_truncation_and_persistence_gaps(command_history):
    history, project = command_history
    observed = b"abcdef"
    now = datetime.now(timezone.utc)
    (
        await history.record_capture(
            engagement_id=project.id,
            session_id="terminal-health",
            operator_id="operator-1",
            capture=CapturedTerminalCommand(
                shell_sequence="9",
                command="printf abcdef",
                cwd="/workspace",
                status="completed",
                exit_code=0,
                started_at=now,
                completed_at=now,
                output=observed[:4],
                observed_output_bytes=len(observed),
                output_sha256=hashlib.sha256(observed).hexdigest(),
                output_truncated=True,
            ),
        )
    )
    assert history.store is not None
    (
        await history.store.append_operation_event(
            "terminal-health",
            "container_terminal",
            project.id,
            "container_terminal.audit_gap",
            {"status": "capture_failed"},
            actor_id="operator-1",
        )
    )

    status = await history.status(project.id)
    assert status.truncated_count == 1
    assert status.audit_gap_count == 1


async def test_audit_row_artifact_entities_and_command_event_commit_atomically(
    command_history,
):
    history, project = command_history
    assert history.store is not None
    record_id = "atomic-terminal-record"
    session_id = "atomic-terminal-session"
    idempotency_key = f"container-terminal:{session_id}:command:{record_id}"
    (
        await history.store.append_operation_event(
            session_id,
            "container_terminal",
            project.id,
            "container_terminal.command",
            {"record_id": "different-record"},
            actor_id="operator-1",
            idempotency_key=idempotency_key,
        )
    )
    now = datetime.now(timezone.utc)
    output = b"atomic result"

    with pytest.raises(IntegrityError):
        (
            await history.record_capture(
                engagement_id=project.id,
                session_id=session_id,
                operator_id="operator-1",
                capture=CapturedTerminalCommand(
                    record_id=record_id,
                    shell_sequence="1",
                    command="printf atomic",
                    cwd="/workspace",
                    status="completed",
                    exit_code=0,
                    started_at=now,
                    completed_at=now,
                    output=output,
                    observed_output_bytes=len(output),
                    output_sha256=hashlib.sha256(output).hexdigest(),
                    output_truncated=False,
                ),
            )
        )

    assert (await history.list(project.id)).records == []
    assert (await history.store.list_entities(Artifact)) == []


async def test_authenticated_terminal_audit_api_is_read_only_and_protects_raw_output(
    tmp_path,
):
    store = NebulaStore(tmp_path / "api-history.db")
    project = await store.create(Engagement(name="History API"))
    artifacts = ArtifactStore(tmp_path / "artifacts")
    app = create_app(store, artifact_store=artifacts, auth_token="history-token")
    history = app.state.terminal_command_history
    history.register_tool_inventory(
        runtime_image_digest="sha256:" + "c" * 64,
        manifest_sha256="d" * 64,
        default_tools=["hashcat", "nmap"],
    )
    output = "Authorization: Bearer super-secret-value\n☃\n".encode()
    now = datetime.now(timezone.utc)
    record = await history.record_capture(
        engagement_id=project.id,
        session_id="terminal-api",
        operator_id="system",
        capture=CapturedTerminalCommand(
            shell_sequence="4",
            command="printf 'api command'",
            cwd="/workspace",
            status="completed",
            exit_code=0,
            started_at=now,
            completed_at=now,
            output=output,
            observed_output_bytes=len(output),
            output_sha256=hashlib.sha256(output).hexdigest(),
            output_truncated=False,
        ),
    )
    base = f"/api/v1/engagements/{project.id}/terminal/commands"
    headers = {"Authorization": "Bearer history-token"}

    async with TestClient(app) as client:
        assert (await client.get(f"{base}/status")).status_code == 401
        assert (await client.get(base)).status_code == 401
        assert (
            await client.put(f"{base}/status", json={"enabled": False})
        ).status_code == 401
        assert (await client.delete(base)).status_code == 401
        assert (
            await client.get(
                f"/api/v1/engagements/{project.id}/terminal/recording-tools"
            )
        ).status_code == 401

        recording_tools_url = (
            f"/api/v1/engagements/{project.id}/terminal/recording-tools"
        )
        catalog = await client.get(recording_tools_url, headers=headers)
        assert catalog.status_code == 200
        assert catalog.json()["effective_tools"] == ["hashcat", "nmap"]
        assert (
            await client.put(
                recording_tools_url,
                json={
                    "custom_tools": [],
                    "disabled_tools": [],
                    "expected_revision": 0,
                    "expected_manifest_sha256": "d" * 64,
                },
            )
        ).status_code == 401
        stale_catalog = await client.put(
            recording_tools_url,
            headers=headers,
            json={
                "custom_tools": [],
                "disabled_tools": [],
                "expected_revision": 0,
                "expected_manifest_sha256": None,
            },
        )
        assert stale_catalog.status_code == 409
        invalid_tool = await client.put(
            recording_tools_url,
            headers=headers,
            json={
                "custom_tools": ["../nmap"],
                "disabled_tools": [],
                "expected_revision": 0,
                "expected_manifest_sha256": "d" * 64,
            },
        )
        assert invalid_tool.status_code == 422
        updated_catalog = await client.put(
            recording_tools_url,
            headers=headers,
            json={
                "custom_tools": ["custom-scanner"],
                "disabled_tools": ["nmap"],
                "expected_revision": 0,
                "expected_manifest_sha256": "d" * 64,
            },
        )
        assert updated_catalog.status_code == 200
        assert updated_catalog.json()["effective_tools"] == [
            "custom-scanner",
            "hashcat",
        ]
        stale_revision = await client.put(
            recording_tools_url,
            headers=headers,
            json={
                "custom_tools": [],
                "disabled_tools": [],
                "expected_revision": 0,
                "expected_manifest_sha256": "d" * 64,
            },
        )
        assert stale_revision.status_code == 409

        status = await client.get(f"{base}/status", headers=headers)
        assert status.status_code == 200
        assert status.json()["enabled"] is True
        assert status.json()["record_count"] == 1
        assert status.json()["capture_mode"] == "selected_tools"
        assert status.json()["truncated_count"] == 0
        assert status.json()["audit_gap_count"] == 0

        page = await client.get(
            base,
            headers=headers,
            params={"search": "API COMMAND", "offset": 0, "limit": 10},
        )
        assert page.status_code == 200
        assert page.json()["total"] == 1
        assert page.json()["records"][0]["command"] == "printf 'api command'"
        filtered = await client.get(
            base,
            headers=headers,
            params={
                "operator_id": "system",
                "session_id": "terminal-api",
                "status": "completed",
                "exit_code": 0,
                "date_from": (now - timedelta(seconds=1)).isoformat(),
                "date_to": (now + timedelta(seconds=1)).isoformat(),
            },
        )
        assert filtered.status_code == 200
        assert [item["id"] for item in filtered.json()["records"]] == [record.id]

        disabled = await client.put(
            f"{base}/status",
            headers=headers,
            json={"enabled": False},
        )
        assert disabled.status_code == 409
        assert disabled.json()["code"] == "immutable_audit_history"

        cleared = await client.delete(base, headers=headers)
        assert cleared.status_code == 409
        assert cleared.json()["code"] == "immutable_audit_history"

        output_url = f"{base}/{record.id}/output"
        expected_redacted = "Authorization: Bearer [REDACTED]\n☃\n".encode()
        redacted = await client.get(output_url, headers=headers)
        assert redacted.content == expected_redacted
        assert b"super-secret-value" not in redacted.content
        snowman_offset = expected_redacted.index("☃".encode())
        first_page = await client.get(
            output_url,
            headers=headers,
            params={"limit": snowman_offset + 1},
        )
        assert first_page.content == expected_redacted[:snowman_offset]
        assert first_page.headers["X-Nebula-Output-Next"] == str(snowman_offset)
        second_page = await client.get(
            output_url,
            headers=headers,
            params={"offset": snowman_offset, "limit": 10},
        )
        assert second_page.content == expected_redacted[snowman_offset:]
        assert (
            await client.get(
                output_url,
                headers=headers,
                params={"offset": snowman_offset + 1},
            )
        ).status_code == 416
        assert (
            await client.get(output_url, headers=headers, params={"raw": True})
        ).status_code == 428
        raw = await client.get(
            output_url,
            headers={**headers, "X-Nebula-Sensitive-Data-Acknowledged": "true"},
            params={"raw": True},
        )
        assert raw.status_code == 200
        assert raw.content == output
        assert raw.headers["Cache-Control"] == "private, no-store"
        assert raw.headers["X-Nebula-Sensitive-Data"] == "unredacted"
        assert "attachment" in raw.headers["Content-Disposition"]

        missing = await client.get(
            "/api/v1/engagements/missing/terminal/commands/status",
            headers=headers,
        )
        assert missing.status_code == 404


async def test_spool_writes_coalesce_durable_syncs_across_chunks(tmp_path, monkeypatch):
    store = NebulaStore(tmp_path / "coalesced.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    project = await store.create(Engagement(name="Coalesced spool syncs"))
    history = TerminalCommandHistory(
        store.database, store=store, artifact_store=artifacts
    )
    nonce = "terminalcoalesce1234"
    parser = history.new_parser(
        nonce=nonce,
        engagement_id=project.id,
        session_id="coalesced-session",
        operator_id="operator-1",
        runtime_image_digest="sha256:" + "a" * 64,
        manifest_sha256="b" * 64,
        default_tools=("printf",),
    )
    await parser.feed_async(
        _audit_frame(
            "Start",
            nonce,
            "40",
            base64.b64encode(b"/workspace"),
            base64.b64encode(b"printf loop"),
        )
        + _audit_frame("Exec", nonce, "40", base64.b64encode(b"printf loop"))
    )
    fsyncs = 0
    metadata_rewrites = 0
    real_fsync = os.fsync
    real_replace = os.replace

    def counting_fsync(descriptor):
        nonlocal fsyncs
        fsyncs += 1
        real_fsync(descriptor)

    def counting_replace(source, destination):
        nonlocal metadata_rewrites
        metadata_rewrites += 1
        real_replace(source, destination)

    monkeypatch.setattr(os, "fsync", counting_fsync)
    monkeypatch.setattr(os, "replace", counting_replace)
    chunk = b"x" * 1024
    for _ in range(64):
        await parser.feed_async(chunk)
    monkeypatch.undo()

    # Every chunk lands in the spool, but the durable work is coalesced instead
    # of three fsyncs (raw, metadata, directory) plus a metadata rename per chunk.
    assert history.spool_root is not None
    raw_path = next(history.spool_root.glob("*.raw"))
    assert raw_path.read_bytes() == chunk * 64
    assert fsyncs <= 6
    assert metadata_rewrites <= 2

    finished = await parser.feed_async(_audit_frame("End", nonce, "40", b"0"))
    assert len(finished.captures) == 1
    record = await history.record_capture(
        engagement_id=project.id,
        session_id="coalesced-session",
        operator_id="operator-1",
        capture=finished.captures[0],
    )
    assert record.output_sha256 == hashlib.sha256(chunk * 64).hexdigest()
    assert record.output_truncated is False
    assert (await history.output_bytes(project.id, record.id, raw=True))[
        0
    ] == chunk * 64
    assert list(history.spool_root.glob("*")) == []


async def test_spool_recovery_tolerates_raw_bytes_ahead_of_metadata(tmp_path):
    store = NebulaStore(tmp_path / "raw-ahead.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    project = await store.create(Engagement(name="Raw-ahead spool recovery"))
    history = TerminalCommandHistory(
        store.database, store=store, artifact_store=artifacts
    )
    nonce = "terminalrawahead1234"
    parser = history.new_parser(
        nonce=nonce,
        engagement_id=project.id,
        session_id="raw-ahead-session",
        operator_id="operator-1",
        runtime_image_digest="sha256:" + "a" * 64,
        manifest_sha256="b" * 64,
        default_tools=("long-running-scan",),
    )
    start = _audit_frame(
        "Start",
        nonce,
        "41",
        base64.b64encode(b"/workspace"),
        base64.b64encode(b"long-running-scan"),
    )
    executed = _audit_frame(
        "Exec",
        nonce,
        "41",
        base64.b64encode(b"long-running-scan"),
    )
    await parser.feed_async(start + executed + b"partial result\n")

    # Core dies after a raw append landed but before the metadata describing it
    # was rewritten: the raw file is ahead of the recorded count and hash.
    assert history.spool_root is not None
    raw_path = next(history.spool_root.glob("*.raw"))
    with raw_path.open("ab") as stream:
        stream.write(b"more output\n")
    full = b"partial result\nmore output\n"

    restarted = TerminalCommandHistory(
        store.database, store=store, artifact_store=artifacts
    )
    assert (await restarted.recover_spools()) == 1
    records = (await restarted.list(project.id)).records
    assert len(records) == 1
    assert records[0].status == "interrupted"
    assert records[0].output_truncated is False
    assert records[0].observed_output_bytes == len(full)
    assert records[0].output_sha256 == hashlib.sha256(full).hexdigest()
    assert (await restarted.output_bytes(project.id, records[0].id, raw=True))[
        0
    ] == full
    assert (await restarted.status(project.id)).audit_gap_count == 0
    assert list(restarted.spool_root.glob("*")) == []


async def test_history_search_matches_non_ascii_text_case_insensitively(
    command_history,
):
    history, project = command_history
    record = await history.record(
        engagement_id=project.id,
        session_id="terminal-1",
        command="grep MÜNCHEN /workspace/notes.txt",
        cwd="/workspace",
        exit_code=0,
    )
    other = await history.record(
        engagement_id=project.id,
        session_id="terminal-1",
        command="nmap -sV TARGET",
        cwd="/workspace",
        exit_code=0,
    )
    assert record is not None
    assert other is not None

    assert (await history.list(project.id, search="münchen")).records == [record]
    assert (await history.list(project.id, search="MÜNCHEN")).records == [record]
    assert (await history.list(project.id, search="Münch")).records == [record]
    assert (await history.list(project.id, search="münchen")).total == 1
    assert (await history.list(project.id, search="target")).records == [other]


pytestmark = pytest.mark.anyio


async def _interrupted_spool(tmp_path, *names: str):
    """Core stopped while one command ran in each named project."""

    store = NebulaStore(tmp_path / "spools.db")
    history = TerminalCommandHistory(
        store.database,
        store=store,
        artifact_store=ArtifactStore(tmp_path / "artifacts"),
    )
    projects = []
    for name in names:
        project = await store.create(Engagement(name=name))
        projects.append(project)
        nonce = "terminalsharedspool"
        history.new_parser(
            nonce=nonce,
            engagement_id=project.id,
            session_id=f"session-{name}",
            operator_id="operator-1",
        ).feed(
            _audit_frame(
                "Start",
                nonce,
                "1",
                base64.b64encode(b"/workspace"),
                base64.b64encode(b"cat notes.txt"),
            )
            + b"output that was not selected"
        )
    return history, projects


async def test_a_project_worker_recovers_only_its_own_spools(tmp_path):
    history, (mine, other) = await _interrupted_spool(tmp_path, "mine", "other")

    assert await history.recover_spools(mine.id) == 1
    assert (await history.status(mine.id)).record_count == 1
    assert (await history.status(other.id)).record_count == 0
    # The other project's files are whole and its own worker recovers them.
    assert len(list(history.spool_root.iterdir())) == 2
    assert await history.recover_spools(other.id) == 1
    assert (await history.status(other.id)).record_count == 1
    assert list(history.spool_root.iterdir()) == []


async def test_a_failed_save_keeps_the_command_but_not_its_unselected_output(
    tmp_path, monkeypatch
):
    history, (project,) = await _interrupted_spool(tmp_path, "failed-save")
    insert = history._insert_metadata_record

    async def unavailable(**_values):
        raise OSError("database unavailable")

    monkeypatch.setattr(history, "_insert_metadata_record", unavailable)
    assert await history.recover_spools() == 0
    assert [path.suffix for path in history.spool_root.iterdir()] == [".json"]

    monkeypatch.setattr(history, "_insert_metadata_record", insert)
    assert await history.recover_spools() == 1
    [record] = (await history.list(project.id)).records
    assert record.command == "cat notes.txt"
    assert record.raw_output_available is False
    assert list(history.spool_root.iterdir()) == []


def test_a_loop_syncs_the_spool_only_for_a_newly_seen_tool(tmp_path, monkeypatch):
    nonce = "terminalloopsync1234"
    parser = Osc633CommandParser(
        nonce=nonce,
        spool_root=tmp_path / "spool",
        spool_context={
            "engagement_id": "project",
            "session_id": "session",
            "operator_id": "operator-1",
        },
        policy_provider=lambda: TerminalRecordingPolicy(
            revision=1,
            effective_tools=frozenset({"nmap"}),
            runtime_image_digest="sha256:" + "a" * 64,
            manifest_sha256="b" * 64,
        ),
    )
    text = base64.b64encode
    parser.feed(_audit_frame("Start", nonce, "9", text(b"/workspace"), text(b"loop")))
    writes = []
    write = terminal_history._write_spool_metadata

    def counted(path, metadata):
        writes.append(list(metadata["matched_tools"]))
        write(path, metadata)

    monkeypatch.setattr(terminal_history, "_write_spool_metadata", counted)
    for _ in range(50):
        parser.feed(_audit_frame("Exec", nonce, "9", text(b"echo target")))
        parser.feed(_audit_frame("Exec", nonce, "9", text(b"nmap target")))

    assert writes == [["nmap"]]
