from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
from datetime import timedelta
import asyncio
import json
import sys
import textwrap
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from types import SimpleNamespace

import httpx
import pytest
from jsonschema import Draft202012Validator

from nebula.v3 import mcp
from nebula.v3.credentials import CredentialStore
from nebula.v3.domain import (
    McpCapabilitySnapshot,
    McpApprovalMode,
    McpServerProfile,
    McpToolSnapshot,
    McpTransport,
    utc_now,
)
from nebula.v3.mcp import (
    McpProbeService,
    build_mcp_tool_plugins,
    mcp_tool_display_name,
    mcp_tool_runtime_name,
)
from nebula.v3.storage import NebulaStore

# A stdio server whose capabilities and per-method errors come from argv, and
# which logs every method it receives so tests can see what the probe asked.
SERVER = textwrap.dedent(
    """
    import json, sys

    capabilities = json.loads(sys.argv[1])
    errors = json.loads(sys.argv[2])
    log = open(sys.argv[3], "a")
    results = {
        "initialize": {"protocolVersion": "2025-06-18", "capabilities": capabilities},
        "tools/list": {"tools": [{"name": "scan", "inputSchema": {"type": "object"}}]},
        "resources/list": {"resources": [{"uri": "test://r", "name": "r"}]},
        "resources/templates/list": {"resourceTemplates": []},
        "prompts/list": {"prompts": [{"name": "p"}]},
    }
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        method = request["method"]
        log.write(method + "\\n")
        log.flush()
        message = {"jsonrpc": "2.0", "id": request["id"]}
        if method in errors:
            code, text = errors[method]
            message["error"] = {"code": code, "message": text}
        else:
            message["result"] = results[method]
        print(json.dumps(message), flush=True)
    """
)


# A server that closes stdout first and only explains itself on stderr a
# moment later, the way a program that fails during setup often does.
LATE_STDERR_SERVER = textwrap.dedent(
    """
    import os, sys, time

    os.close(1)
    time.sleep(0.2)
    sys.stderr.write("boom: missing config\\n")
    sys.stderr.flush()
    sys.exit(1)
    """
)


async def _stdio_service(tmp_path, capabilities, errors=None, *, source=SERVER):
    script = tmp_path / "server.py"
    script.write_text(source, encoding="utf-8")
    log = tmp_path / "methods.log"
    store = NebulaStore(tmp_path / "mcp.db")
    profile = await store.create(
        McpServerProfile(
            name="probe",
            transport=McpTransport.STDIO,
            command=sys.executable,
            arguments=[
                str(script),
                json.dumps(capabilities),
                json.dumps(errors or {}),
                str(log),
            ],
            trusted_stdio=True,
        )
    )
    service = McpProbeService(
        store,
        credential_store=CredentialStore(),
        workspace_resolver=lambda _: tmp_path,
    )
    return store, profile, service, log


async def _probe(tmp_path, capabilities, errors=None):
    _, profile, service, log = await _stdio_service(tmp_path, capabilities, errors)
    report = await service.probe(profile.id, engagement_id="eng")
    methods = log.read_text().split() if log.exists() else []
    return report, methods


@pytest.mark.parametrize("phase", ["before", "success", "failure"])
async def test_project_mcp_probe_refuses_foreign_lookup_and_save(
    tmp_path, monkeypatch, phase
):
    store = NebulaStore(tmp_path / "scope.db")
    profile = await store.create(
        McpServerProfile(
            name="Scoped",
            transport="streamable_http",
            url="https://example.test/mcp",
            metadata={"engagement_id": "other" if phase == "before" else "selected"},
        )
    )
    service = McpProbeService(
        store, credential_store=CredentialStore(), workspace_resolver=lambda _: tmp_path
    )
    calls = []

    class Client:
        async def request(self, method, params):
            calls.append(method)
            if method == "initialize":
                (
                    await store.update(
                        McpServerProfile,
                        profile.id,
                        {"metadata": {"engagement_id": "other"}},
                        expected_revision=profile.revision,
                    )
                )
                if phase == "failure":
                    raise mcp.McpProbeError("synthetic failure")
                return {"protocolVersion": "2025-06-18", "capabilities": {}}
            return {"tools": []}

        async def notify(self, method):
            pass

        async def close(self):
            calls.append("close")

    async def connect(*args, **kwargs):
        calls.append("connect")
        return Client()

    monkeypatch.setattr(service, "_connect", connect)
    with pytest.raises(mcp.McpProbeError, match="not in the selected project"):
        (await service.probe(profile.id, engagement_id="selected"))
    current = await store.get(McpServerProfile, profile.id)
    assert current.capabilities == profile.capabilities
    assert current.metadata == {"engagement_id": "other"}
    assert current.revision == profile.revision + (phase != "before")
    assert calls == (
        []
        if phase == "before"
        else [
            "connect",
            "initialize",
            *([] if phase == "failure" else ["tools/list"]),
            "close",
        ]
    )


async def _http_service(tmp_path, *, startup: float, tool: float):
    store = NebulaStore(tmp_path / "mcp.db")
    profile = await store.create(
        McpServerProfile(
            name="remote",
            transport=McpTransport.STREAMABLE_HTTP,
            url="http://127.0.0.1:1/mcp",
            enabled=True,
            startup_timeout_seconds=startup,
            tool_timeout_seconds=tool,
            capabilities=McpCapabilitySnapshot(
                tools=[McpToolSnapshot(name="scan", input_schema={"type": "object"})],
                checked_at=utc_now(),
            ),
        )
    )
    service = McpProbeService(
        store,
        credential_store=CredentialStore(),
        workspace_resolver=lambda _: tmp_path,
    )
    return profile, service


def _slow_http_server(monkeypatch, *, answers_after: float, seen: dict):
    """Route the MCP HTTP client to a server whose tools/call takes a while.

    httpx.MockTransport does not enforce timeouts, so the handler raises the
    ReadTimeout a real transport raises when the server outlasts the request's
    read timeout. ``seen`` collects the timeouts each method was sent with.
    """

    async def handler(request: httpx.Request) -> httpx.Response:
        message = json.loads(request.content)
        method = message.get("method")
        timeouts = dict(request.extensions.get("timeout") or {})
        seen[method] = timeouts
        if "id" not in message:
            return httpx.Response(202)
        if method == "tools/call":
            read = timeouts.get("read")
            if read is not None and answers_after > read:
                raise httpx.ReadTimeout(
                    "server outlasted the read timeout", request=request
                )
            result = {"content": [{"type": "text", "text": "done"}]}
        else:
            result = {"protocolVersion": "2025-06-18", "capabilities": {}}
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": message["id"], "result": result}
        )

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )


async def test_unadvertised_resources_and_prompts_are_not_requested(tmp_path):
    report, methods = await _probe(
        tmp_path,
        {"tools": {}},
        {name: [-32600, "Unsupported"] for name in ("resources/list", "prompts/list")},
    )

    assert report.compatible is True, report.detail
    assert [tool.name for tool in report.capabilities.tools] == ["scan"]
    assert report.capabilities.resources is False
    assert report.capabilities.prompts is False
    assert methods == ["initialize", "tools/list"]


async def test_tools_are_listed_even_when_the_capability_is_omitted(tmp_path):
    report, methods = await _probe(tmp_path, {})

    assert report.compatible is True, report.detail
    assert [tool.name for tool in report.capabilities.tools] == ["scan"]
    assert methods == ["initialize", "tools/list"]


@pytest.mark.parametrize("message", ["Unsupported", "Unknown method", ""])
async def test_method_not_found_code_is_optional_whatever_the_message(
    tmp_path, message
):
    report, _ = await _probe(
        tmp_path,
        {"tools": {}, "resources": {}, "prompts": {}},
        {
            "resources/list": [-32601, message],
            "resources/templates/list": [-32601, message],
            "prompts/list": [-32601, message],
        },
    )

    assert report.compatible is True, report.detail
    assert report.capabilities.resources is False
    assert report.capabilities.prompts is False


async def test_other_errors_fail_the_probe_even_if_they_say_not_found(tmp_path):
    report, _ = await _probe(
        tmp_path,
        {"tools": {}},
        {"tools/list": [-32603, "Config file not found"]},
    )

    assert report.compatible is False
    assert "Config file not found" in (report.detail or "")
    assert report.capabilities.tools == []


async def test_advertised_resources_and_prompts_are_still_discovered(tmp_path):
    report, methods = await _probe(
        tmp_path, {"tools": {}, "resources": {}, "prompts": {}}
    )

    assert report.compatible is True, report.detail
    assert report.capabilities.resources is True
    assert report.capabilities.prompts is True
    assert methods == [
        "initialize",
        "tools/list",
        "resources/list",
        "resources/templates/list",
        "prompts/list",
    ]


async def test_http_tool_call_waits_for_the_tool_timeout_not_the_startup_timeout(
    tmp_path, monkeypatch
):
    seen: dict = {}
    _slow_http_server(monkeypatch, answers_after=1.0, seen=seen)
    profile, service = await _http_service(tmp_path, startup=0.2, tool=5.0)

    result = await service.call_tool(
        profile, engagement_id="eng", tool_name="scan", arguments={}
    )

    assert result["content"] == [{"type": "text", "text": "done"}]
    assert seen["initialize"]["read"] == pytest.approx(0.2)
    assert seen["tools/call"]["connect"] == pytest.approx(0.2)
    assert seen["tools/call"]["read"] == pytest.approx(5.0)


async def test_http_tool_timeout_is_reported_as_timed_out(tmp_path, monkeypatch):
    _slow_http_server(monkeypatch, answers_after=1.0, seen={})
    profile, service = await _http_service(tmp_path, startup=0.2, tool=0.5)
    [plugin] = await build_mcp_tool_plugins(service, (profile,))
    recorded = []
    monkeypatch.setattr(
        mcp,
        "record_caught_exception",
        lambda *args, **kwargs: recorded.append((args, kwargs)),
    )

    result = await plugin.execute(
        SimpleNamespace(engagement_id="eng", arguments={}), None
    )

    assert result.exit_code == 1
    assert result.execution["timed_out"] is True
    assert recorded[0][0][:3] == (
        "harnesses",
        "harnesses.mcp.tool_call_failed",
        "An MCP tool call could not complete.",
    )
    assert recorded[0][1] == {
        "stage": "execute",
        "metadata": {"transport": "mcp", "operation": "call_tool"},
    }


async def test_mcp_plugin_carries_a_readable_name_beside_its_runtime_name(tmp_path):
    """The runtime name routes the call; the display name is what a person reads."""

    profile, service = await _http_service(tmp_path, startup=0.2, tool=0.5)
    [plugin] = await build_mcp_tool_plugins(service, (profile,))

    assert plugin.spec.name == mcp_tool_runtime_name(profile.id, "scan")
    assert plugin.spec.name != plugin.spec.display_name
    assert plugin.spec.display_name == "remote · scan"


async def test_rebuilt_mcp_tools_reuse_validated_schema_but_recheck_nested_edits(
    tmp_path, monkeypatch
):
    profile, service = await _http_service(tmp_path, startup=0.2, tool=0.5)
    schema = {
        "type": "object",
        "properties": {
            "mcp_schema_cache_regression": {
                "type": "object",
                "properties": {"value": {"type": "string"}},
            }
        },
    }
    profile.capabilities.tools[0].input_schema = schema
    original_check = Draft202012Validator.check_schema
    checked = 0

    def count_checks(cls, candidate):
        nonlocal checked
        if "mcp_schema_cache_regression" in candidate.get("properties", {}):
            checked += 1
        return original_check(candidate)

    monkeypatch.setattr(Draft202012Validator, "check_schema", classmethod(count_checks))

    (await build_mcp_tool_plugins(service, (profile,)))
    (await build_mcp_tool_plugins(service, (profile.model_copy(deep=True),)))
    assert checked == 1

    schema["properties"]["mcp_schema_cache_regression"]["properties"]["value"][
        "type"
    ] = "integer"
    (await build_mcp_tool_plugins(service, (profile,)))
    assert checked == 2

    schema["properties"]["mcp_schema_cache_regression"]["properties"]["value"][
        "type"
    ] = "not-a-json-schema-type"
    with pytest.raises(ValueError, match="invalid JSON Schema"):
        (await build_mcp_tool_plugins(service, (profile,)))
    assert checked == 3


async def test_concurrent_mcp_turns_check_the_same_new_schema_once(
    tmp_path, monkeypatch
):
    profile, service = await _http_service(tmp_path, startup=0.2, tool=0.5)
    profile.capabilities.tools[0].input_schema = {
        "type": "object",
        "properties": {"mcp_schema_parallel_regression": {"type": "string"}},
    }
    original_check = Draft202012Validator.check_schema
    checked = 0
    entered = Event()
    release = Event()
    start = Barrier(4)

    def count_checks(cls, candidate):
        nonlocal checked
        if "mcp_schema_parallel_regression" in candidate.get("properties", {}):
            checked += 1
            entered.set()
            assert release.wait(timeout=2)
        return original_check(candidate)

    monkeypatch.setattr(Draft202012Validator, "check_schema", classmethod(count_checks))

    def build():
        # No engagement/policy lookup occurs here: only frozen schema CPU work.
        # Separate workers contend on the shared schema compilation cache.
        import asyncio

        start.wait(timeout=2)
        return asyncio.run(
            build_mcp_tool_plugins(service, (profile.model_copy(deep=True),))
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(build) for _ in range(4)]
        assert entered.wait(timeout=2)
        time.sleep(0.1)
        release.set()
        for future in futures:
            assert len(future.result(timeout=2)) == 1
    assert checked == 1


async def test_open_world_mcp_is_explicitly_network_capable_and_deny_is_bypassable(
    tmp_path,
):
    profile, service = await _http_service(tmp_path, startup=0.2, tool=0.5)
    denied = profile.model_copy(update={"default_approval": McpApprovalMode.DENY})
    [bounded] = await build_mcp_tool_plugins(service, (denied,))
    assert bounded.spec.policy_deny_reason is not None

    [plugin] = await build_mcp_tool_plugins(service, (denied,), bypass_permissions=True)
    assert plugin.spec.network_access is True
    assert plugin.spec.opaque_network_access is True
    assert plugin.spec.policy_deny_reason is not None
    assert plugin.spec.target_argument is None


def test_mcp_display_name_stays_bounded_and_single_line(tmp_path):
    assert mcp_tool_display_name("a\n b", "c\td") == "a b · c d"
    assert mcp_tool_display_name("", "") == "MCP · tool"
    long = mcp_tool_display_name("s" * 200, "t" * 200)
    assert len(long) == 80 + 3 + 100


@pytest.mark.parametrize("owner", [None, "eng"])
async def test_probe_keeps_discovered_tools_when_the_profile_changes_meanwhile(
    tmp_path, monkeypatch, owner
):
    store, profile, service, _ = await _stdio_service(tmp_path, {"tools": {}})
    if owner:
        profile = await store.update(
            McpServerProfile,
            profile.id,
            {"metadata": {"engagement_id": owner}},
            expected_revision=profile.revision,
        )
    original = McpProbeService._optional_list

    async def edit_profile_during_listing(client, method):
        if method == "tools/list":
            latest = await store.get(McpServerProfile, profile.id)
            (
                await store.update(
                    McpServerProfile,
                    profile.id,
                    {"tool_timeout_seconds": 90},
                    expected_revision=latest.revision,
                )
            )
        return await original(client, method)

    monkeypatch.setattr(
        McpProbeService, "_optional_list", staticmethod(edit_profile_during_listing)
    )

    report = await service.probe(profile.id, engagement_id="eng")

    assert report.compatible is True, report.detail
    stored = await store.get(McpServerProfile, profile.id)
    assert [tool.name for tool in stored.capabilities.tools] == ["scan"]
    assert stored.tool_timeout_seconds == 90


async def test_stdio_exit_message_waits_briefly_for_stderr(tmp_path):
    _, profile, service, _ = await _stdio_service(
        tmp_path, {}, source=LATE_STDERR_SERVER
    )

    report = await service.probe(profile.id, engagement_id="eng")

    assert report.compatible is False
    assert "exited during discovery" in (report.detail or "")
    assert "boom: missing config" in (report.detail or "")


# A server that answers initialize and then reads, but never answers, one
# named method: the probe would otherwise wait on it forever.
SILENT_SERVER = textwrap.dedent(
    """
    import json, sys

    capabilities = json.loads(sys.argv[1])
    silent = json.loads(sys.argv[2])
    results = {
        "initialize": {"protocolVersion": "2025-06-18", "capabilities": capabilities},
        "tools/list": {"tools": []},
        "resources/list": {"resources": []},
        "resources/templates/list": {"resourceTemplates": []},
    }
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request or request["method"] in silent:
            continue
        message = {"jsonrpc": "2.0", "id": request["id"]}
        message["result"] = results[request["method"]]
        print(json.dumps(message), flush=True)
    """
)


@pytest.mark.parametrize("method", ["tools/list", "resources/list", "prompts/list"])
async def test_probe_gives_up_on_a_server_that_stops_answering(tmp_path, method):
    store, profile, service, _ = await _stdio_service(
        tmp_path,
        {"tools": {}, "resources": {}, "prompts": {}},
        {method: True},
        source=SILENT_SERVER,
    )
    profile = await store.update(
        McpServerProfile,
        profile.id,
        {"startup_timeout_seconds": 0.5},
        expected_revision=profile.revision,
    )

    # Before the bound, this probe never returned.
    report = await asyncio.wait_for(
        service.probe(profile.id, engagement_id="eng"), timeout=10
    )

    assert report.compatible is False
    assert f"did not answer {method} within 0.5 s" in (report.detail or "")


async def test_http_session_close_gives_up_on_a_trickled_reply(monkeypatch):
    # Each byte resets httpx's read timeout; ending the session must not hold
    # a probe (project work) for as long as the server keeps trickling.
    monkeypatch.setattr(mcp, "MCP_SESSION_CLOSE_TIMEOUT_SECONDS", 0.2)

    class Trickle(httpx.AsyncByteStream):
        async def __aiter__(self):
            while True:
                yield b" "
                await asyncio.sleep(0.05)

    deletes: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        deletes.append(request.method)
        return httpx.Response(200, stream=Trickle())

    client = mcp._HttpMcpClient("https://mcp.invalid/api", {}, 10)
    client.session_id = "session-a"
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    await asyncio.wait_for(client.close(), timeout=5)

    assert deletes == ["DELETE"]
    assert client.client.is_closed


async def test_a_hung_vault_fails_the_probe_not_the_event_loop(tmp_path, monkeypatch):
    # A locked Secret Service collection can wait forever on a prompt nobody
    # sees. Its blocking call must fail this probe, not freeze the worker.
    import threading

    from nebula.v3 import credentials as credentials_module

    monkeypatch.setattr(credentials_module, "CREDENTIAL_VAULT_TIMEOUT_SECONDS", 0.3)
    release = threading.Event()

    class HungVault(CredentialStore):
        def resolve(self, reference):
            release.wait(30)
            raise AssertionError("the hung vault was released")

    store = NebulaStore(tmp_path / "mcp.db")
    profile = await store.create(
        McpServerProfile(
            name="vaulted",
            transport=McpTransport.STREAMABLE_HTTP,
            url="https://mcp.invalid/api",
            auth_mode="bearer",
            bearer_secret_ref="vault:" + "a" * 32,
        )
    )
    service = McpProbeService(
        store, credential_store=HungVault(), workspace_resolver=lambda _: tmp_path
    )
    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.02)

    running = asyncio.create_task(ticker())
    try:
        report = await asyncio.wait_for(
            service.probe(profile.id, engagement_id="eng"), timeout=10
        )
    finally:
        running.cancel()
        release.set()
    assert report.compatible is False
    assert "credential vault did not answer within 0.3 s" in (report.detail or "")
    # The event loop kept running while the vault call hung.
    assert ticks >= 5


pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
async def test_http_sse_answer_survives_crlf_and_unicode_line_separators(newline):
    # The tool has already run when this answer arrives, so misreading it
    # reports finished work as failed.
    text = "one\u2028two\u2029three\u0085four"

    def handler(request: httpx.Request) -> httpx.Response:
        progress = {"jsonrpc": "2.0", "method": "notifications/message"}
        answer = {"jsonrpc": "2.0", "id": 1, "result": {"text": text}}
        stream = "".join(
            f"event: message\ndata: {json.dumps(item, ensure_ascii=False)}\n\n"
            for item in (progress, answer)
        )
        return httpx.Response(
            200,
            content=stream.replace("\n", newline).encode(),
            headers={"content-type": "text/event-stream"},
        )

    client = mcp._HttpMcpClient("https://mcp.invalid/api", {}, 10)
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        assert await client.request("tools/call", {}) == {"text": text}
    finally:
        await client.close()


def _paged_probe(tmp_path, monkeypatch, pages):
    """A probe service whose server answers tools/list from ``pages`` in order.

    Each page is ``(tools, nextCursor)``; the last one repeats if asked again.
    """
    asked = []

    class Paged(mcp._McpClient):
        async def exchange(self, message, *, notification=False, timeout=None):
            if notification:
                return None
            result = {"capabilities": {}}
            if message["method"] == "tools/list":
                tools, cursor = pages[min(len(asked), len(pages) - 1)]
                asked.append(message["params"].get("cursor"))
                result = {"tools": tools, "nextCursor": cursor}
            return {"id": message["id"], "result": result}

    service = McpProbeService(
        NebulaStore(tmp_path / "mcp.db"),
        credential_store=CredentialStore(),
        workspace_resolver=lambda _: tmp_path,
    )

    async def connect(*_args, **_kwargs):
        return Paged()

    recorded = []
    monkeypatch.setattr(service, "_connect", connect)
    monkeypatch.setattr(
        mcp,
        "record_diagnostic",
        lambda *args, **fields: recorded.append((args[2], fields["metadata"])),
        raising=False,
    )
    return service, asked, recorded


async def _probe_paged(service):
    profile = await service.store.create(
        McpServerProfile(
            name="paged",
            transport=McpTransport.STREAMABLE_HTTP,
            url="https://mcp.invalid/api",
        )
    )
    return await service.probe(profile.id)


def _named(*names):
    return [{"name": name} for name in names]


@pytest.mark.parametrize(
    ("pages", "asked", "names", "stopped"),
    [
        (
            [(_named("a"), "b"), (_named("b"), "c"), (_named("c"), "")],
            [None, "b", "c"],
            ["a", "b", "c"],
            None,
        ),
        # A repeated cursor used to fail the whole probe, which left a server
        # that ignores ``cursor`` with no tools although its first page was
        # good. Following it would loop, so paging stops and keeps what it has.
        (
            [(_named("a"), "same"), (_named("b"), "same")],
            [None, "same"],
            ["a", "b"],
            "repeated_cursor",
        ),
        # A page may be empty and still name the next one.
        (
            [(_named("a"), "b"), ([], "c"), (_named("c"), None)],
            [None, "b", "c"],
            ["a", "c"],
            None,
        ),
        # The same page under a fresh cursor each time.
        (
            [(_named("a", "b"), "1"), (_named("a", "b"), "2")],
            [None, "1"],
            ["a", "b"],
            "no_new_tools",
        ),
    ],
)
async def test_probe_reads_every_tools_page_and_stops_when_they_repeat(
    tmp_path, monkeypatch, pages, asked, names, stopped
):
    service, requests, recorded = _paged_probe(tmp_path, monkeypatch, pages)
    report = await _probe_paged(service)

    assert report.compatible, report.detail
    assert [tool.name for tool in report.capabilities.tools] == names
    assert requests == asked
    assert recorded == (
        [
            (
                "harnesses.mcp.tools_paging_stopped",
                {"reason": stopped, "tool_count": len(names)},
            )
        ]
        if stopped
        else []
    )


@pytest.mark.parametrize(
    ("pages", "detail"),
    [
        ([(_named("a"), "b"), (None, None)], "invalid page"),
        ([(_named("a"), "b"), ([{}], None)], "invalid tool"),
        ([(_named("a"), 7)], "nextCursor"),
        (
            [
                (_named(*(f"a{index}" for index in range(1_500))), "b"),
                (_named(*(f"b{index}" for index in range(501))), None),
            ],
            "more than 2000 tools",
        ),
    ],
)
async def test_probe_still_refuses_malformed_or_oversized_tools_pages(
    tmp_path, monkeypatch, pages, detail
):
    service, _requests, _recorded = _paged_probe(tmp_path, monkeypatch, pages)
    report = await _probe_paged(service)

    assert not report.compatible
    assert detail in report.detail


async def test_a_failed_probe_keeps_the_tools_of_an_unchanged_server(
    tmp_path, monkeypatch
):
    pages = [(_named("a"), None)]
    service, _requests, _recorded = _paged_probe(tmp_path, monkeypatch, pages)
    report = await _probe_paged(service)
    assert report.compatible, report.detail
    store, server_id = service.store, report.profile_id
    before = (await store.get(McpServerProfile, server_id)).capabilities

    async def down(*_args, **_kwargs):
        raise mcp.McpProbeError("connection refused")

    monkeypatch.setattr(service, "_connect", down)
    report = await service.probe(server_id)
    assert not report.compatible
    failed = await store.get(McpServerProfile, server_id)
    assert failed.capabilities.tools == before.tools
    assert failed.capabilities.checked_at == before.checked_at
    assert failed.capabilities.failed_at is not None
    assert failed.capabilities.detail == "connection refused"
    failed = await store.update(
        McpServerProfile,
        server_id,
        {"enabled": True},
        expected_revision=failed.revision,
    )
    # The next message with this server is still accepted.
    assert await mcp.resolve_mcp_profiles(store, [server_id]) == (failed,)

    await store.update(
        McpServerProfile,
        server_id,
        {"url": "https://other.invalid/api"},
        expected_revision=failed.revision,
    )
    await service.probe(server_id)
    moved = await store.get(McpServerProfile, server_id)
    assert moved.capabilities.tools == []


@pytest.mark.parametrize("edited", [False, True])
async def test_a_failed_probe_keeps_tools_an_earlier_release_saved_unless_edited(
    tmp_path, monkeypatch, edited
):
    service, _requests, _recorded = _paged_probe(
        tmp_path, monkeypatch, [(_named("a"), None)]
    )
    store, server_id = service.store, (await _probe_paged(service)).profile_id
    saved = await store.get(McpServerProfile, server_id)
    # Earlier releases saved the check's time and tools, and no connection.
    checked_at = utc_now() - timedelta(minutes=1 if edited else 0)
    await store.update(
        McpServerProfile,
        server_id,
        {
            "capabilities": saved.capabilities.model_copy(
                update={"connection_sha256": None, "checked_at": checked_at}
            ),
            # The address changed after that check.
            **({"url": "https://other.invalid/api"} if edited else {}),
        },
        expected_revision=saved.revision,
    )

    async def down(*_args, **_kwargs):
        raise mcp.McpProbeError("connection refused")

    monkeypatch.setattr(service, "_connect", down)
    # The second failure finds the profile written by the first.
    for _ in range(2):
        assert not (await service.probe(server_id)).compatible
        known = (await store.get(McpServerProfile, server_id)).capabilities
        assert [tool.name for tool in known.tools] == ([] if edited else ["a"])
        assert known.failed_at is not None
    if edited:
        return
    # A later move to another server still drops them.
    current = await store.get(McpServerProfile, server_id)
    await store.update(
        McpServerProfile,
        server_id,
        {"url": "https://other.invalid/api"},
        expected_revision=current.revision,
    )
    await service.probe(server_id)
    moved = await store.get(McpServerProfile, server_id)
    assert moved.capabilities.tools == []


async def test_a_server_request_with_the_same_id_is_not_the_answer():
    def handler(request: httpx.Request) -> httpx.Response:
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        answer = {"jsonrpc": "2.0", "id": 1, "result": {"text": "done"}}
        return httpx.Response(
            200,
            content="".join(f"data: {json.dumps(m)}\n\n" for m in (ping, answer)),
            headers={"content-type": "text/event-stream"},
        )

    client = mcp._HttpMcpClient("https://mcp.invalid/api", {}, 10)
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        assert await client.request("tools/call", {}) == {"text": "done"}
    finally:
        await client.close()


async def test_a_stdio_server_request_with_the_same_id_is_not_the_answer(tmp_path):
    source = SERVER.replace(
        "    print(json.dumps(message), flush=True)",
        "    print(json.dumps({'jsonrpc': '2.0', 'id': request['id'],"
        " 'method': 'ping'}), flush=True)\n"
        "    print(json.dumps(message), flush=True)",
    )
    assert source != SERVER
    _, profile, service, _ = await _stdio_service(
        tmp_path, {"tools": {}}, source=source
    )
    report = await service.probe(profile.id, engagement_id="eng")
    assert report.compatible is True, report.detail


async def test_a_byte_order_mark_does_not_hide_a_stdio_answer(tmp_path):
    source = SERVER.replace(
        "    print(json.dumps(message), flush=True)",
        "    print('\\ufeff' + json.dumps(message), flush=True)",
    )
    assert source != SERVER
    store, profile, service, _ = await _stdio_service(
        tmp_path,
        {"tools": {}},
        source="import sys\nsys.stdout.reconfigure(encoding='utf-8')\n" + source,
    )
    await store.update(McpServerProfile, profile.id, {"startup_timeout_seconds": 3})
    report = await service.probe(profile.id, engagement_id="eng")
    assert report.compatible is True, report.detail


@pytest.mark.parametrize(
    "printed", ["Enter API token: ", "Starting\\nEnter API token: "]
)
async def test_a_stdio_server_that_asks_for_input_says_so(tmp_path, printed):
    store, profile, service, _ = await _stdio_service(
        tmp_path,
        {"tools": {}},
        source=f"import time\nprint('{printed}', end='', flush=True)\ntime.sleep(60)\n",
    )
    profile = await store.update(
        McpServerProfile, profile.id, {"startup_timeout_seconds": 1}
    )
    report = await service.probe(profile.id, engagement_id="eng")
    assert "did not answer initialize within 1 s" in (report.detail or "")
    assert "Enter API token:" in (report.detail or "")


async def test_a_banner_on_stdout_does_not_fail_a_stdio_server(tmp_path):
    script = tmp_path / "server.py"
    script.write_text(
        "print('Example MCP server running on stdio', flush=True)\n"
        "print('[INFO] ready', flush=True)\n" + SERVER,
        encoding="utf-8",
    )
    store = NebulaStore(tmp_path / "mcp.db")
    profile = await store.create(
        McpServerProfile(
            name="Chatty",
            transport=McpTransport.STDIO,
            command=sys.executable,
            arguments=[str(script), '{"tools": {}}', "{}", str(tmp_path / "log")],
            trusted_stdio=True,
        )
    )
    service = McpProbeService(
        store,
        credential_store=CredentialStore(),
        workspace_resolver=lambda _: tmp_path,
    )
    report = await service.probe(profile.id, engagement_id="eng")
    assert report.compatible, report.detail
    assert [tool.name for tool in report.capabilities.tools] == ["scan"]


def _http_client(handler) -> mcp._HttpMcpClient:
    client = mcp._HttpMcpClient(
        "https://mcp.invalid/mcp", {"Authorization": "Bearer secret"}, 2
    )
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return client


@pytest.mark.parametrize("location", ["/mcp/", "http://mcp.invalid/mcp/"])
async def test_http_follows_a_redirect_on_the_same_server(location):
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        if request.url.path == "/mcp":
            return httpx.Response(307, headers={"location": location})
        assert request.headers["authorization"] == "Bearer secret"
        body = json.loads(request.content)
        return httpx.Response(200, json={"id": body["id"], "result": {"ok": True}})

    client = _http_client(handler)
    try:
        assert await client.request("initialize", {}) == {"ok": True}
        assert await client.request("tools/list", {}) == {"ok": True}
    finally:
        await client.close()
    moved = "https://mcp.invalid/mcp/"
    assert asked == ["https://mcp.invalid/mcp", moved, moved]


async def test_http_never_sends_credentials_to_a_redirect_elsewhere():
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.host)
        return httpx.Response(307, headers={"location": "https://other.invalid/mcp"})

    client = _http_client(handler)
    try:
        with pytest.raises(mcp.McpProbeError, match="https://other.invalid/mcp"):
            await client.request("initialize", {})
    finally:
        await client.close()
    assert asked == ["mcp.invalid"]


async def test_http_names_the_https_address_a_server_insists_on():
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        return httpx.Response(308, headers={"location": "https://mcp.invalid/mcp"})

    client = mcp._HttpMcpClient("http://mcp.invalid/mcp", {}, 2)
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(mcp.McpProbeError, match="https://mcp.invalid/mcp"):
            await client.request("initialize", {})
    finally:
        await client.close()
    assert asked == ["http://mcp.invalid/mcp"]


async def test_http_answer_arrives_while_the_server_holds_the_stream_open():
    class HeldOpen(httpx.AsyncByteStream):
        async def __aiter__(self):
            answer = json.dumps(
                {"jsonrpc": "2.0", "id": 1, "result": {"text": "é"}},
                ensure_ascii=False,
            )
            frame = f"data: {answer}\n\n".encode()
            middle = frame.index("é".encode()) + 1
            yield frame[:middle]
            yield frame[middle:]
            await asyncio.sleep(3600)

    client = _http_client(
        lambda _request: httpx.Response(
            200, stream=HeldOpen(), headers={"content-type": "text/event-stream"}
        )
    )
    try:
        answer = await asyncio.wait_for(client.request("tools/call", {}), timeout=5)
    finally:
        await client.close()
    assert answer == {"text": "é"}
