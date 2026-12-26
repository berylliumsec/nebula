"""Explicit MCP discovery without inheriting ambient user configuration."""

from __future__ import annotations

from .async_utils import MaybeAsync

from .async_utils import resolve_workspace

from .diagnostics import (
    create_diagnostic_task,
    gather_diagnostic,
    record_caught_exception,
    record_diagnostic,
)

import asyncio
import codecs
import hashlib
import json
import os
import secrets
import shutil
import sys
import tempfile
from datetime import timedelta
from contextvars import ContextVar
from dataclasses import dataclass, field
from collections.abc import Callable, Collection
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
from jsonschema import Draft202012Validator, SchemaError
from pydantic import Field

from ..sse import SseDecoder, SseEvent
from .credentials import CredentialError, CredentialStore, vault_call
from .domain import (
    McpAuthMode,
    McpApprovalMode,
    AutomationProjectPolicy,
    McpCapabilitySnapshot,
    McpCwdPolicy,
    McpServerProfile,
    McpToolSnapshot,
    McpTransport,
    NebulaModel,
    RiskClass,
    utc_now,
)
from . import mcp_gateway as gateway_shim
from .mcp_gateway import MAX_MCP_MESSAGE_BYTES, MCP_PROTOCOL_VERSION
from .mcp_scope import mcp_metadata_is_visible
from .redaction import redact_text_strict
from .storage import NebulaStore

# A frozen Core relaunch may need one-file extraction and platform verification.
GATEWAY_STARTUP_TIMEOUT_SECONDS = 30.0
# How long Codex waits for one Nebula gateway call before abandoning it.
GATEWAY_TOOL_TIMEOUT_SECONDS = 900.0
MAX_MCP_TOOL_RESPONSE_BYTES = 100 * 1024 * 1024
# A one-file Core unpacks its whole runtime (hundreds of MB) before Python
# starts. Its bootloader reuses the running Core's unpacked directory for a
# relaunch of the same executable that carries these variables, so the shim
# starts in milliseconds instead of seconds. Vendors pass MCP servers only the
# environment they are given, so the launch forwards them explicitly.
_FROZEN_RELAUNCH_ENVIRONMENT_PREFIXES = ("_PYI_", "_MEIPASS")


def _executable_identity(path: str) -> tuple[int, int, int, int] | None:
    try:
        status = os.stat(path)
    except OSError:  # diagnostic-expected: an unreadable executable is never reused
        return None
    return (status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns)


# Recorded when Core imports this module, which is during startup.
_STARTUP_EXECUTABLE_IDENTITY = _executable_identity(sys.executable)


def _frozen_relaunch_environment() -> dict[str, str]:
    """Return the variables that let the shim reuse Core's unpacked runtime.

    An executable replaced on disk since Core started (a package upgrade) is
    a different build; it must unpack its own runtime rather than borrow this
    process's, so the variables are withheld and the shim starts cold.
    """

    if not getattr(sys, "frozen", False):
        return {}
    identity = _executable_identity(sys.executable)
    if identity is None or identity != _STARTUP_EXECUTABLE_IDENTITY:
        return {}
    return {
        name: value
        for name, value in os.environ.items()
        if name.startswith(_FROZEN_RELAUNCH_ENVIRONMENT_PREFIXES)
    }


JSONRPC_METHOD_NOT_FOUND = -32601
# The stored capability snapshot holds at most this many tools.
MAX_MCP_TOOLS = 2_000
MAX_MCP_REDIRECTS = 3
# How soon after its check a probe's result is saved, at most.
PROBE_SAVE_WINDOW = timedelta(seconds=2)


class McpProbeError(RuntimeError):
    """An operator-safe discovery failure.

    ``code`` carries the JSON-RPC error code when the server answered with an
    error response, so callers can branch on it instead of on message text.
    """

    def __init__(
        self,
        message: str,
        *,
        code: int | None = None,
        usage_reason: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.usage_reason = usage_reason
        if usage_reason is not None:
            self._nebula_before_execution = True


class McpProbeReport(NebulaModel):
    profile_id: str
    compatible: bool
    capabilities: McpCapabilitySnapshot
    detail: str | None = Field(default=None, max_length=1_000)


# How long a server may take, after Nebula abandons a request, to receive
# notifications/cancelled and wind down before its connection is closed. It
# bounds the whole cancel, so a stuck server never holds the turn longer.
MCP_CANCEL_GRACE_SECONDS = 1.5


class _McpClient:
    def __init__(self, *, response_limit: int = MAX_MCP_MESSAGE_BYTES) -> None:
        self.next_id = 1
        self.last_request_id: int | None = None
        self.response_limit = response_limit

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        """Send one request; ``timeout`` bounds waiting for its answer.

        Callers still wrap the call in ``asyncio.wait_for``; the per-request
        timeout lets transports that enforce their own read deadline (HTTP)
        wait as long as the caller does instead of cutting off at the
        connection default.
        """

        request_id = self.next_id
        self.next_id += 1
        self.last_request_id = request_id
        response = await self.exchange(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
                **({"params": params} if params is not None else {}),
            },
            timeout=timeout,
        )
        if not isinstance(response, dict) or response.get("id") != request_id:
            raise McpProbeError(f"MCP {method} returned an uncorrelated response")
        if response.get("error") is not None:
            error = response["error"]
            message = error.get("message") if isinstance(error, dict) else error
            code = error.get("code") if isinstance(error, dict) else None
            raise McpProbeError(
                f"MCP {method} failed: {_safe(message)}",
                code=code
                if isinstance(code, int) and not isinstance(code, bool)
                else None,
            )
        return response.get("result")

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        await self.exchange(
            {
                "jsonrpc": "2.0",
                "method": method,
                **({"params": params} if params is not None else {}),
            },
            notification=True,
        )

    async def exchange(
        self,
        message: dict[str, Any],
        *,
        notification: bool = False,
        timeout: float | None = None,
    ) -> Any:
        raise NotImplementedError

    async def cancel(self, request_id: int, reason: str) -> None:
        """Tell the server Nebula abandoned ``request_id``, then let it wind down.

        A server that releases what a request holds (a lock, a lease, a child
        process) only on a graceful cancel would otherwise keep holding it
        after Nebula closes the connection. The whole cancel is bounded by
        ``MCP_CANCEL_GRACE_SECONDS``; a failure to deliver it is recorded and
        the caller closes the connection as it would have anyway.
        """

        loop = asyncio.get_running_loop()
        deadline = loop.time() + MCP_CANCEL_GRACE_SECONDS
        try:
            await asyncio.wait_for(
                self.notify(
                    "notifications/cancelled",
                    {"requestId": request_id, "reason": reason},
                ),
                timeout=MCP_CANCEL_GRACE_SECONDS,
            )
            remaining = deadline - loop.time()
            if remaining > 0:
                await self._wind_down(remaining)
        except Exception as caught_error:  # diagnostic-expected: cancel is best effort; close still runs
            record_caught_exception(
                "harnesses",
                "harnesses.mcp.cancel_not_delivered",
                "Nebula could not notify an MCP server that a call was cancelled.",
                caught_error,
                stage="mcp",
            )

    async def _wind_down(self, timeout: float) -> None:
        """Wait up to ``timeout`` for the server to finish after a cancel."""

        del timeout

    async def printed(self) -> str:
        """What a server that did not answer printed instead, if anything."""

        return ""

    async def close(self) -> None:
        return None


def _answers(value: Any, request: dict[str, Any]) -> bool:
    """Whether a message is the response to ``request``, not one of its own kind."""

    return (
        isinstance(value, dict)
        and "method" not in value
        and value.get("id") == request.get("id")
    )


class _StdioMcpClient(_McpClient):
    def __init__(
        self,
        process: asyncio.subprocess.Process,
        *,
        response_limit: int = MAX_MCP_MESSAGE_BYTES,
    ) -> None:
        super().__init__(response_limit=response_limit)
        self.process = process
        self.stderr_tail = ""
        self.skipped_output = ""
        self.stderr_task = create_diagnostic_task(
            self._stderr(),
            feature="harnesses",
            event_code="harnesses.mcp.stderr_reader",
            failure_message="The MCP stderr supervisor stopped unexpectedly.",
            name="nebula-mcp-stderr",
        )

    async def exchange(
        self,
        message: dict[str, Any],
        *,
        notification: bool = False,
        timeout: float | None = None,
    ) -> Any:
        # Pipe reads carry no deadline of their own; the caller's wait_for
        # bounds them, so the per-request timeout is not needed here.
        del timeout
        if self.process.stdin is None or self.process.stdout is None:
            raise McpProbeError("MCP stdio transport is unavailable")
        encoded = json.dumps(message, separators=(",", ":")).encode() + b"\n"
        self.process.stdin.write(encoded)
        await self.process.stdin.drain()
        if notification:
            return None
        while True:
            try:
                line = await self.process.stdout.readline()
            except ValueError as exc:
                raise McpProbeError(
                    "MCP response exceeded its bounded response limit"
                ) from exc
            if not line:
                # A server usually explains its exit on stderr right around the
                # time stdout closes; give the reader a moment so the failure
                # message carries that explanation instead of nothing.
                if not self.stderr_task.done():
                    try:
                        await asyncio.wait_for(asyncio.shield(self.stderr_task), 0.5)
                    except Exception:  # diagnostic-expected: stderr still open or its reader already reported its own failure; report what was captured
                        pass
                said = self.stderr_tail or self.skipped_output
                detail = f": {said}" if said else ""
                raise McpProbeError(f"MCP stdio server exited during discovery{detail}")
            if len(line) > self.response_limit:
                raise McpProbeError("MCP response exceeded its bounded response limit")
            # Some runtimes start their output with a byte-order mark.
            line = line.removeprefix(b"\xef\xbb\xbf")
            if not line.lstrip().startswith(b"{"):
                # Many servers print a start-up banner or log line to stdout.
                # Protocol messages are objects, so this is not one of them.
                self._skip_output(line)
                continue
            try:
                response = json.loads(line)
            except json.JSONDecodeError as exc:
                record_caught_exception(
                    "harnesses",
                    "harnesses.mcp.caught_failure_001",
                    "A handled harnesses operation raised an exception.",
                    exc,
                    stage="mcp",
                )
                raise McpProbeError("MCP stdio server returned malformed JSON") from exc
            # Ignore protocol notifications while waiting for the correlated response.
            # A server numbers its own requests, so one can share this ID.
            if _answers(response, message):
                return response

    async def printed(self) -> str:
        if self.process.stdout is not None:
            try:
                # A prompt for input has no line end, so it was never read.
                rest = await asyncio.wait_for(self.process.stdout.read(8_000), 0.1)
                self._skip_output(rest)
            except TimeoutError:
                # diagnostic-expected: the server printed nothing more.
                pass
        return self.skipped_output.strip()

    def _skip_output(self, line: bytes) -> None:
        text = redact_text_strict(line.decode("utf-8", errors="replace"))
        if not text.strip():
            return
        if not self.skipped_output:
            record_diagnostic(
                "warning",
                "harnesses",
                "harnesses.mcp.stdout_text_skipped",
                "An MCP server printed text that is not a protocol message to "
                "stdout; Core skipped it.",
                outcome="fallback",
                stage="mcp",
                metadata={"byte_count": len(line)},
            )
        self.skipped_output = (self.skipped_output + text)[-8_000:]

    async def _wind_down(self, timeout: float) -> None:
        # Closing stdin is the stdio transport's graceful shutdown signal. A
        # server that exits within the grace has handled the cancel; one that
        # does not is terminated by close() as before.
        if self.process.returncode is not None:
            return
        if self.process.stdin is not None and not self.process.stdin.is_closing():
            self.process.stdin.close()
        try:
            await asyncio.wait_for(self.process.wait(), timeout=timeout)
        except (
            TimeoutError
        ):  # diagnostic-expected: close() terminates a server that outlives the grace
            return

    async def _stderr(self) -> None:
        if self.process.stderr is None:
            return
        while chunk := await self.process.stderr.read(4096):
            text = redact_text_strict(chunk.decode("utf-8", errors="replace"))
            self.stderr_tail = (self.stderr_tail + text)[-8_000:]

    async def close(self) -> None:
        if self.process.returncode is None:
            self.process.terminate()
            try:
                await asyncio.wait_for(self.process.wait(), timeout=3)
            except asyncio.TimeoutError as caught_error:
                record_caught_exception(
                    "harnesses",
                    "harnesses.mcp.caught_failure_002",
                    "A handled harnesses operation raised an exception.",
                    caught_error,
                    stage="mcp",
                )
                self.process.kill()
                await self.process.wait()
        if not self.stderr_task.done():
            self.stderr_task.cancel()
        await gather_diagnostic(
            self.stderr_task,
            feature="harnesses",
            event_code="harnesses.mcp.stderr_cleanup_failed",
            failure_message="The MCP stderr supervisor did not stop cleanly.",
            stage="cleanup",
        )


class _HttpMcpClient(_McpClient):
    def __init__(
        self,
        url: str,
        headers: dict[str, str],
        timeout: float,
        *,
        response_limit: int = MAX_MCP_MESSAGE_BYTES,
    ) -> None:
        super().__init__(response_limit=response_limit)
        self.url = url
        self.headers = headers
        self.startup_timeout = timeout
        self.session_id: str | None = None
        self.client = httpx.AsyncClient(
            follow_redirects=False,
            timeout=timeout,
            trust_env=False,
        )

    async def exchange(
        self,
        message: dict[str, Any],
        *,
        notification: bool = False,
        timeout: float | None = None,
    ) -> Any:
        headers = {
            **self.headers,
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
        }
        if self.session_id:
            headers["MCP-Session-Id"] = self.session_id
        payload = bytearray()
        # Connecting is bounded by the startup timeout; waiting for the answer
        # is bounded by the request's own timeout, which for tools/call is the
        # tool timeout rather than the (much shorter) startup timeout.
        request_timeout = httpx.Timeout(
            self.startup_timeout,
            read=self.startup_timeout if timeout is None else timeout,
        )
        for redirects in range(MAX_MCP_REDIRECTS + 1):
            async with self.client.stream(
                "POST",
                self.url,
                headers=headers,
                json=message,
                timeout=request_timeout,
            ) as response:
                if response.is_redirect:
                    self.url = self._redirected(response, redirects)
                    continue
                if response.status_code in {401, 403}:
                    raise McpProbeError("MCP HTTP authentication failed")
                if response.status_code >= 400:
                    raise McpProbeError(
                        f"MCP HTTP returned status {response.status_code}"
                    )
                discovered_session = response.headers.get("MCP-Session-Id")
                if discovered_session:
                    self.session_id = discovered_session
                if notification or response.status_code == 202:
                    return None
                media_type = response.headers.get("content-type", "").split(";", 1)[0]
                if media_type == "text/event-stream":
                    return await self._stream_answer(response, message)
                async for chunk in response.aiter_bytes():
                    if len(payload) + len(chunk) > self.response_limit:
                        raise McpProbeError(
                            "MCP response exceeded its bounded response limit"
                        )
                    payload.extend(chunk)
                break
        try:
            return json.loads(payload)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            record_caught_exception(
                "harnesses",
                "harnesses.mcp.caught_failure_004",
                "A handled harnesses operation raised an exception.",
                exc,
                stage="mcp",
            )
            raise McpProbeError("MCP HTTP returned malformed JSON") from exc

    def _redirected(self, response: httpx.Response, redirects: int) -> str:
        """The address a server moved this endpoint to, on the same server.

        Frameworks answer ``/mcp`` with a redirect to ``/mcp/``, and behind a
        TLS proxy they name ``http``. The configured origin is kept, so the
        saved credentials only ever go where the operator sent them.
        """

        current = httpx.URL(self.url)
        location = response.headers.get("location", "")
        try:
            target = current.join(location)
        except httpx.InvalidURL:
            # diagnostic-expected: an unusable address is reported just below.
            target = None
        if target is None or not location:
            raise McpProbeError("MCP HTTP returned a redirect without an address")
        same_server = target.host == current.host and (
            target.port == current.port
            or (target.port is None and target.scheme != current.scheme)
        )
        # The same address over TLS: asking the configured one again repeats this.
        needs_tls = (current.scheme, target.scheme) == (
            "http",
            "https",
        ) and target.raw_path == current.raw_path
        if response.status_code not in {307, 308} or not same_server or needs_tls:
            shown = target.copy_with(query=None, fragment=None, userinfo=b"")
            raise McpProbeError(
                f"MCP HTTP server redirects to {shown}; if you trust that "
                "address, use it as the server URL"
            )
        if redirects >= MAX_MCP_REDIRECTS:
            raise McpProbeError("MCP HTTP server redirected too many times")
        return str(current.copy_with(raw_path=target.raw_path))

    async def _stream_answer(
        self, response: httpx.Response, message: dict[str, Any]
    ) -> Any:
        """Read events until the answer; a server may hold the stream open after it."""

        decoder = SseDecoder()
        characters = codecs.getincrementaldecoder("utf-8")(errors="replace")
        received = 0

        def answer(events: list[SseEvent]) -> Any:
            for event in events:
                data = "\n".join(event.data)
                if not data.strip():
                    continue
                try:
                    value = json.loads(data)
                except json.JSONDecodeError as exc:
                    record_caught_exception(
                        "harnesses",
                        "harnesses.mcp.caught_failure_003",
                        "A handled harnesses operation raised an exception.",
                        exc,
                        stage="mcp",
                    )
                    raise McpProbeError("MCP HTTP returned malformed SSE JSON") from exc
                if _answers(value, message):
                    return value
            return None

        async for chunk in response.aiter_bytes():
            received += len(chunk)
            if received > self.response_limit:
                raise McpProbeError("MCP response exceeded its bounded response limit")
            found = answer(list(decoder.feed(characters.decode(chunk))))
            if found is not None:
                return found
        found = answer(
            [*decoder.feed(characters.decode(b"", final=True)), *decoder.finish()]
        )
        if found is None:
            raise McpProbeError("MCP HTTP SSE response omitted the correlated result")
        return found

    async def close(self) -> None:
        try:
            if self.session_id:
                try:
                    # Ending the session is a courtesy to the server. Its
                    # reply must not hold the caller (a probe runs as project
                    # work) while a server trickles it byte by byte.
                    await asyncio.wait_for(
                        self.client.delete(
                            self.url,
                            headers={
                                **self.headers,
                                "MCP-Session-Id": self.session_id,
                                "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
                            },
                        ),
                        timeout=MCP_SESSION_CLOSE_TIMEOUT_SECONDS,
                    )
                except (httpx.HTTPError, TimeoutError) as caught_error:
                    record_caught_exception(
                        "harnesses",
                        "harnesses.mcp.caught_failure_005",
                        "A handled harnesses operation raised an exception.",
                        caught_error,
                        stage="mcp",
                    )
        finally:
            await self.client.aclose()


# How long an HTTP MCP server may take to acknowledge the end of a session.
MCP_SESSION_CLOSE_TIMEOUT_SECONDS = 10.0


class McpProbeService:
    def __init__(
        self,
        store: NebulaStore,
        *,
        credential_store: CredentialStore,
        workspace_resolver: (MaybeAsync[[str], Path]),
    ) -> None:
        self.store = store
        self.credential_store = credential_store
        self.workspace_resolver = workspace_resolver
        self.security_tools: Any | None = None
        self.notebook_tools: Any | None = None

    def bind_security_tools(self, service: Any) -> None:
        self.security_tools = service

    def bind_notebooks(self, service: Any) -> None:
        from .notebook_mcp import NotebookMcpTools

        self.notebook_tools = NotebookMcpTools(self.store, service)

    async def probe(
        self, profile_id: str, *, engagement_id: str | None = None
    ) -> McpProbeReport:
        profile = await self.store.get(McpServerProfile, profile_id)
        self._require_probe_scope(profile, engagement_id)
        if profile.metadata.get("built_in") == "notebook_v1":
            if self.notebook_tools is None or engagement_id != profile.metadata.get(
                "engagement_id"
            ):
                raise McpProbeError("Notebook profile belongs to another project")
            return McpProbeReport(
                profile_id=profile.id,
                compatible=True,
                capabilities=profile.capabilities,
            )
        if profile.transport == McpTransport.BUILTIN:
            if self.security_tools is None:
                raise McpProbeError("Security Tools are unavailable in this Core")
            snapshot = self.security_tools.capabilities()
            latest = await self.store.get(McpServerProfile, profile.id)
            self._require_probe_scope(latest, engagement_id)
            (
                await self.store.update(
                    McpServerProfile,
                    latest.id,
                    {"capabilities": snapshot},
                    expected_revision=latest.revision,
                )
            )
            return McpProbeReport(
                profile_id=profile.id, compatible=True, capabilities=snapshot
            )
        client: _McpClient | None = None
        try:
            client = await self._connect(profile, engagement_id)
            initialize = await self._bounded(
                client,
                client.request(
                    "initialize",
                    {
                        "protocolVersion": MCP_PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": {"name": "nebula-core", "version": "3"},
                    },
                ),
                profile,
                "initialize",
            )
            if not isinstance(initialize, dict):
                raise McpProbeError("MCP initialize result must be an object")
            server_capabilities = initialize.get("capabilities")
            if not isinstance(server_capabilities, dict):
                server_capabilities = {}
            if "elicitation" in server_capabilities:
                raise McpProbeError(
                    "MCP server requires elicitation/forms, which this release does not support"
                )
            # Every later exchange has the same bound as initialize: the probe
            # runs as project work, and a server that stops answering must not
            # hold that project's later work forever.
            await self._bounded(
                client,
                client.notify("notifications/initialized"),
                profile,
                "notifications/initialized",
            )
            # tools/list is always attempted so servers that omit the tools
            # capability still work; resources and prompts are only requested
            # when advertised, as the MCP lifecycle requires.
            tools_result = await self._bounded(
                client, self._all_tools(client), profile, "tools/list"
            )
            resources_result: dict[str, Any] = {}
            templates_result: dict[str, Any] = {}
            if "resources" in server_capabilities:
                resources_result = await self._bounded_list(
                    client, profile, "resources/list"
                )
                templates_result = await self._bounded_list(
                    client, profile, "resources/templates/list"
                )
            prompts_result: dict[str, Any] = {}
            if "prompts" in server_capabilities:
                prompts_result = await self._bounded_list(
                    client, profile, "prompts/list"
                )
            tools = self._tools(tools_result)
            snapshot = McpCapabilitySnapshot(
                protocol_version=str(
                    initialize.get("protocolVersion") or MCP_PROTOCOL_VERSION
                ),
                tools=tools,
                resources=bool(
                    resources_result.get("resources")
                    or templates_result.get("resourceTemplates")
                ),
                prompts=bool(prompts_result.get("prompts")),
                instructions=(
                    str(initialize.get("instructions"))[:10_000]
                    if initialize.get("instructions")
                    else None
                ),
                checked_at=utc_now(),
                connection_sha256=_connection_sha256(profile),
                detail=(
                    "Tool/resource/prompt schemas validated; list_changed is supported "
                    "by connected harness transports when the server advertises it."
                ),
            )
        except Exception as exc:
            record_caught_exception(
                "harnesses",
                "harnesses.mcp.caught_failure_006",
                "A handled harnesses operation raised an exception.",
                exc,
                stage="mcp",
            )
            detail = _safe(exc)
            latest = await self.store.get(McpServerProfile, profile.id)
            self._require_probe_scope(latest, engagement_id)
            # A short outage must not take a working server's tools from every
            # chat. Tools another connection listed are not this server's.
            known = latest.capabilities
            connection = _connection_sha256(latest)
            failed = (
                known.model_copy(
                    update={
                        "failed_at": utc_now(),
                        "detail": detail,
                        "connection_sha256": connection,
                    }
                )
                if known.connection_sha256 == connection
                or _unsigned_tools_are_current(latest)
                else McpCapabilitySnapshot(
                    checked_at=utc_now(), failed_at=utc_now(), detail=detail
                )
            )
            (
                await self.store.update(
                    McpServerProfile,
                    latest.id,
                    {"capabilities": failed},
                    expected_revision=latest.revision,
                )
            )
            return McpProbeReport(
                profile_id=profile.id,
                compatible=False,
                capabilities=failed,
                detail=detail,
            )
        finally:
            if client is not None:
                await client.close()
        # The profile may have been edited while the server was being probed.
        # Persist the discovered snapshot onto the latest revision; a conflict
        # from a concurrent write in this window is a real conflict and is
        # raised as one rather than recorded as an incompatible server.
        latest = await self.store.get(McpServerProfile, profile.id)
        self._require_probe_scope(latest, engagement_id)
        (
            await self.store.update(
                McpServerProfile,
                latest.id,
                {"capabilities": snapshot},
                expected_revision=latest.revision,
            )
        )
        return McpProbeReport(
            profile_id=profile.id,
            compatible=True,
            capabilities=snapshot,
        )

    @staticmethod
    def _require_probe_scope(
        profile: McpServerProfile, engagement_id: str | None
    ) -> None:
        if engagement_id is not None and not mcp_metadata_is_visible(
            profile.metadata, engagement_id
        ):
            raise McpProbeError(
                "MCP server is not in the selected project",
                usage_reason="project_mismatch",
            )

    async def _connect(
        self,
        profile: McpServerProfile,
        engagement_id: str | None,
        *,
        response_limit: int = MAX_MCP_MESSAGE_BYTES,
    ) -> _McpClient:
        if profile.transport == McpTransport.STDIO:
            if not profile.trusted_stdio:
                raise McpProbeError(
                    "stdio MCP probing executes a trusted local program; trust must be explicit"
                )
            command = Path(profile.command or "")
            if not command.is_absolute() or not command.is_file():
                raise McpProbeError("MCP command must be an existing absolute file")
            if profile.cwd_policy == McpCwdPolicy.WORKSPACE:
                if not engagement_id:
                    raise McpProbeError(
                        "workspace-scoped MCP probing requires engagement_id"
                    )
                cwd = await resolve_workspace(self.workspace_resolver, engagement_id)
            else:
                cwd = Path(profile.cwd or "")
            environment = dict(profile.environment)
            for name, reference in profile.environment_secret_refs.items():
                environment[name] = await self._secret(reference)
            process = await asyncio.create_subprocess_exec(
                str(command),
                *profile.arguments,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(cwd),
                env=_process_environment(environment),
                limit=response_limit + 1,
            )
            return _StdioMcpClient(process, response_limit=response_limit)
        headers: dict[str, str] = {}
        if profile.auth_mode == McpAuthMode.BEARER and profile.bearer_secret_ref:
            headers["Authorization"] = "Bearer " + await self._secret(
                profile.bearer_secret_ref
            )
        for name, reference in profile.header_secret_refs.items():
            headers[name] = await self._secret(reference)
        return _HttpMcpClient(
            profile.url or "",
            headers,
            profile.startup_timeout_seconds,
            response_limit=response_limit,
        )

    async def call_tool(
        self,
        profile: McpServerProfile,
        *,
        engagement_id: str,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        """Invoke one frozen, selected upstream tool through Core."""

        if not profile.enabled:
            raise McpProbeError(
                "selected MCP server is disabled", usage_reason="server_disabled"
            )
        snapshot = next(
            (item for item in profile.capabilities.tools if item.name == tool_name),
            None,
        )
        if snapshot is None:
            raise McpProbeError(
                "selected MCP tool is absent from the frozen snapshot",
                usage_reason="tool_unavailable",
            )
        if profile.enabled_tools and tool_name not in profile.enabled_tools:
            raise McpProbeError(
                "selected MCP tool is outside the server allow list",
                usage_reason="tool_disabled",
            )
        if tool_name in profile.disabled_tools:
            raise McpProbeError(
                "selected MCP tool is disabled", usage_reason="tool_disabled"
            )
        errors = list(
            Draft202012Validator(snapshot.input_schema).iter_errors(arguments)
        )
        if errors:
            raise McpProbeError(
                f"MCP tool arguments are invalid: {errors[0].message}",
                usage_reason="invalid_arguments",
            ) from errors[0]
        if profile.transport == McpTransport.BUILTIN:
            if profile.metadata.get("built_in") == "notebook_v1":
                if self.notebook_tools is None or engagement_id != profile.metadata.get(
                    "engagement_id"
                ):
                    raise McpProbeError(
                        "Notebook profile belongs to another project",
                        usage_reason="project_mismatch",
                    )
                current = await self.store.get(McpServerProfile, profile.id)
                if (
                    not current.enabled
                    or current.metadata.get("engagement_id") != engagement_id
                ):
                    raise McpProbeError(
                        "Notebook MCP grant was revoked", usage_reason="grant_revoked"
                    )
                if tool_name not in {tool.name for tool in usable_mcp_tools(current)}:
                    raise McpProbeError(
                        "Notebook MCP tool grant was revoked",
                        usage_reason="grant_revoked",
                    )
                return await self.notebook_tools.call_tool(
                    engagement_id, tool_name, arguments
                )
            if self.security_tools is None:
                raise McpProbeError(
                    "Security Tools are unavailable in this Core",
                    usage_reason="builtin_unavailable",
                )
            current = await self.store.get(McpServerProfile, profile.id)
            if not current.enabled or current.transport != McpTransport.BUILTIN:
                raise McpProbeError(
                    "Security Tools were disabled after this turn began",
                    usage_reason="grant_revoked",
                )
            return await self.security_tools.call_tool(
                engagement_id, tool_name, arguments
            )
        client = await self._connect(
            profile,
            engagement_id,
            response_limit=MAX_MCP_TOOL_RESPONSE_BYTES,
        )
        try:
            initialize = await asyncio.wait_for(
                client.request(
                    "initialize",
                    {
                        "protocolVersion": MCP_PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": {"name": "nebula-core-gateway", "version": "3"},
                    },
                ),
                timeout=profile.startup_timeout_seconds,
            )
            if not isinstance(initialize, dict):
                raise McpProbeError("MCP initialize result must be an object")
            await client.notify("notifications/initialized")
            try:
                result = await asyncio.wait_for(
                    client.request(
                        "tools/call",
                        {"name": tool_name, "arguments": arguments},
                        timeout=profile.tool_timeout_seconds,
                    ),
                    timeout=profile.tool_timeout_seconds,
                )
            except (
                TimeoutError,
                httpx.TimeoutException,
                asyncio.CancelledError,
            ) as stop:
                # Closing alone kills a stdio server mid-request; tell it the
                # call was abandoned first so it can release what it holds.
                if client.last_request_id is not None:
                    await client.cancel(
                        client.last_request_id,
                        "Nebula cancelled the tool call"
                        if isinstance(stop, asyncio.CancelledError)
                        else "Nebula timed out the tool call after "
                        f"{profile.tool_timeout_seconds:g} seconds",
                    )
                raise
            if not isinstance(result, dict):
                raise McpProbeError("MCP tools/call result must be an object")
            return result
        finally:
            await client.close()

    async def _secret(self, reference: str) -> str:
        try:
            # The vault call blocks; off the event loop, and bounded.
            resolved = await vault_call(self.credential_store.resolve, reference)
            return resolved.get_secret_value()
        except (CredentialError, ValueError) as exc:
            record_caught_exception(
                "harnesses",
                "harnesses.mcp.caught_failure_007",
                "A handled harnesses operation raised an exception.",
                exc,
                stage="mcp",
            )
            raise McpProbeError(str(exc)) from exc

    @staticmethod
    async def _bounded(
        client: _McpClient, awaitable, profile: McpServerProfile, method: str
    ):
        try:
            return await asyncio.wait_for(
                awaitable, timeout=profile.startup_timeout_seconds
            )
        except TimeoutError as exc:
            printed = await client.printed()
            raise McpProbeError(
                f"MCP server did not answer {method} within "
                f"{profile.startup_timeout_seconds:g} s"
                + (f"; it printed: {printed}" if printed else "")
            ) from exc

    async def _bounded_list(
        self, client: _McpClient, profile: McpServerProfile, method: str
    ) -> dict[str, Any]:
        return await self._bounded(
            client, self._optional_list(client, method), profile, method
        )

    @staticmethod
    async def _optional_list(client: _McpClient, method: str) -> dict[str, Any]:
        try:
            result = await client.request(method, {})
        except McpProbeError as exc:
            record_caught_exception(
                "harnesses",
                "harnesses.mcp.caught_failure_008",
                "A handled harnesses operation raised an exception.",
                exc,
                stage="mcp",
            )
            if exc.code == JSONRPC_METHOD_NOT_FOUND:
                return {}
            raise
        return result if isinstance(result, dict) else {}

    @classmethod
    async def _all_tools(cls, client: _McpClient) -> dict[str, Any]:
        """Read every ``tools/list`` page; the caller bounds the whole read.

        A server that ignores ``cursor`` answers with a page already read, so
        paging stops there and keeps the tools it has.
        """

        result = await cls._optional_list(client, "tools/list")
        page = result.get("tools")
        if not isinstance(page, list):
            return result
        tools = list(page)
        names = {cls._tool_name(raw) for raw in page}
        seen: set[str] = set()
        # Some servers mark the last page with an empty cursor instead of none.
        while cursor := result.get("nextCursor"):
            if not isinstance(cursor, str):
                raise McpProbeError("MCP tools/list returned an invalid nextCursor")
            if cursor in seen:
                cls._record_stopped_paging("repeated_cursor", len(tools))
                break
            seen.add(cursor)
            result = await client.request("tools/list", {"cursor": cursor})
            page = result.get("tools") if isinstance(result, dict) else None
            if not isinstance(page, list):
                raise McpProbeError("MCP tools/list returned an invalid page")
            # Only names from earlier pages are skipped; a name listed twice
            # in one page stays an error.
            added = [raw for raw in page if cls._tool_name(raw) not in names]
            if page and not added:
                cls._record_stopped_paging("no_new_tools", len(tools))
                break
            tools.extend(added)
            names.update(cls._tool_name(raw) for raw in added)
            if len(tools) > MAX_MCP_TOOLS:
                raise McpProbeError(
                    f"MCP server offers more than {MAX_MCP_TOOLS} tools"
                )
        return {"tools": tools}

    @staticmethod
    def _tool_name(raw: Any) -> str:
        if not isinstance(raw, dict) or not isinstance(raw.get("name"), str):
            raise McpProbeError("MCP tools/list returned an invalid tool")
        return raw["name"]

    @staticmethod
    def _record_stopped_paging(reason: str, tool_count: int) -> None:
        record_diagnostic(
            "warning",
            "harnesses",
            "harnesses.mcp.tools_paging_stopped",
            "An MCP server repeated a tools/list page or cursor; the tools read "
            "so far were kept, and any it lists later are missing.",
            outcome="degraded",
            stage="mcp",
            metadata={"reason": reason, "tool_count": tool_count},
        )

    @staticmethod
    def _tools(result: dict[str, Any]) -> list[McpToolSnapshot]:
        raw_tools = result.get("tools")
        if not isinstance(raw_tools, list):
            return []
        tools: list[McpToolSnapshot] = []
        names: set[str] = set()
        for raw in raw_tools:
            name = McpProbeService._tool_name(raw)
            if name in names:
                raise McpProbeError(f"MCP tools/list returned duplicate tool {name!r}")
            names.add(name)
            schema = raw.get("inputSchema") or {"type": "object"}
            if not isinstance(schema, dict):
                raise McpProbeError(f"MCP tool {name!r} inputSchema must be an object")
            try:
                Draft202012Validator.check_schema(schema)
            except SchemaError as exc:
                record_caught_exception(
                    "harnesses",
                    "harnesses.mcp.caught_failure_009",
                    "A handled harnesses operation raised an exception.",
                    exc,
                    stage="mcp",
                )
                raise McpProbeError(f"MCP tool {name!r} has an invalid schema") from exc
            annotations = raw.get("annotations")
            annotations = annotations if isinstance(annotations, dict) else {}
            meta = raw.get("_meta")
            meta = meta if isinstance(meta, dict) else {}
            credential_hint = meta.get("nebula/credentialed")
            annotations_complete = all(
                key in annotations
                for key in (
                    "readOnlyHint",
                    "destructiveHint",
                    "idempotentHint",
                    "openWorldHint",
                )
            ) and isinstance(credential_hint, bool)
            tools.append(
                McpToolSnapshot(
                    name=name,
                    description=str(raw.get("description") or "")[:10_000],
                    input_schema=schema,
                    read_only=annotations.get("readOnlyHint") is True,
                    destructive=annotations.get("destructiveHint") is not False,
                    idempotent=annotations.get("idempotentHint") is True,
                    open_world=annotations.get("openWorldHint") is not False,
                    credentialed=(
                        credential_hint if isinstance(credential_hint, bool) else None
                    ),
                    annotations_complete=annotations_complete,
                )
            )
        return tools


def _process_environment(extra: dict[str, str]) -> dict[str, str]:
    import os

    keep = {
        key: value
        for key, value in os.environ.items()
        if key
        in {
            "HOME",
            "USER",
            "LOGNAME",
            "LANG",
            "LC_ALL",
            "PATH",
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
        }
    }
    keep.update(extra)
    return keep


def _safe(value: Any) -> str:
    if isinstance(value, BaseException):
        value = str(value) or type(value).__name__
    text = redact_text_strict(str(value)).strip()
    return (text or "MCP probe failed")[:1_000]


def mcp_tool_display_name(server_name: str, tool_name: str) -> str:
    """Readable identity for an MCP tool, for ledgers and approval cards.

    ``mcp_tool_runtime_name`` builds the name the model and the broker use; it
    carries a profile digest so two servers can expose the same tool name. That
    digest is meaningless to an operator reading a conversation, so every
    surface a person reads gets this instead.
    """

    server = " ".join(server_name.split())[:80] or "MCP"
    tool = " ".join(tool_name.split())[:100] or "tool"
    return f"{server} · {tool}"


def mcp_tool_runtime_name(profile_id: str, tool_name: str) -> str:
    digest = (
        __import__("hashlib")
        .sha256(f"{profile_id}\0{tool_name}".encode("utf-8"))
        .hexdigest()[:12]
    )
    stem = __import__("re").sub(r"[^a-z0-9_.-]+", "-", tool_name.casefold())
    stem = stem.strip(".-") or "tool"
    return f"mcp.{digest}.{stem[:80]}"


def _connection_sha256(profile: McpServerProfile) -> str:
    """Which server a profile reaches. Rotated credentials reach the same one."""

    return hashlib.sha256(
        json.dumps(
            [
                profile.transport.value,
                profile.command,
                profile.arguments,
                profile.url,
                profile.environment,
                profile.cwd_policy.value,
                profile.cwd,
            ],
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()


def _unsigned_tools_are_current(profile: McpServerProfile) -> bool:
    """Whether tools saved without a connection digest are this connection's.

    Earlier releases saved none. Saving a probe's tools also set the profile's
    ``updated_at``, so tools checked just before it mean that nothing, the
    connection included, was edited since. A later edit of any kind leaves no
    proof, and the tools are not kept.
    """

    known = profile.capabilities
    return (
        known.connection_sha256 is None
        and known.checked_at is not None
        and bool(known.tools)
        and timedelta() <= profile.updated_at - known.checked_at <= PROBE_SAVE_WINDOW
    )


def _mcp_tool_risk(tool: McpToolSnapshot, profile: McpServerProfile) -> RiskClass:
    if profile.metadata.get("built_in") == "notebook_v1":
        return RiskClass.LOCAL_READ if tool.read_only else RiskClass.WORKSPACE_WRITE
    if profile.transport == McpTransport.BUILTIN:
        return RiskClass.LOCAL_READ if tool.read_only else RiskClass.NETWORK_ACTION
    if tool.credentialed:
        return RiskClass.CREDENTIAL_USE
    if tool.destructive:
        return RiskClass.DESTRUCTIVE_CHANGE
    if tool.read_only:
        return RiskClass.LOCAL_READ
    return RiskClass.WORKSPACE_WRITE


def _mcp_requires_approval(profile: McpServerProfile, tool: McpToolSnapshot) -> bool:
    mode = profile.tool_overrides.get(tool.name, profile.default_approval)
    if mode == McpApprovalMode.DENY:
        return True
    if mode == McpApprovalMode.ALLOW:
        return tool.destructive and tool.name not in profile.tool_overrides
    if mode == McpApprovalMode.ASK:
        return True
    return not (
        profile.capabilities.checked_at is not None
        and tool.annotations_complete
        and tool.read_only
        and not tool.destructive
        and not tool.open_world
        and tool.credentialed is False
    )


async def build_mcp_tool_plugins(
    service: McpProbeService,
    profiles: tuple[McpServerProfile, ...],
    *,
    engagement_id: str | None = None,
    bypass_permissions: bool = False,
) -> list[Any]:
    """Freeze selected upstream MCP tools into ordinary broker plugins."""

    # Local import keeps MCP transport discovery independent from the broker.
    from .tools import GuidedToolError, ToolExecutionResult, ToolPlugin, ToolSpec

    allow_all = bool(
        engagement_id
        and any(
            item.browser_security_allow_all
            for item in (
                await service.store.list_entities(
                    AutomationProjectPolicy, engagement_id=engagement_id, limit=1
                )
            )
        )
    )

    class McpToolPlugin(ToolPlugin):
        def __init__(
            self, profile: McpServerProfile, snapshot: McpToolSnapshot
        ) -> None:
            self.profile = profile
            self.snapshot = snapshot
            schema = dict(snapshot.input_schema)
            schema.setdefault("type", "object")
            self.spec = ToolSpec(
                name=mcp_tool_runtime_name(profile.id, snapshot.name),
                description=(
                    f"{snapshot.description}"
                    + (
                        f"\n{profile.capabilities.instructions}"
                        if profile.transport == McpTransport.BUILTIN
                        and profile.capabilities.instructions
                        else ""
                    )
                    # The chat's tool instructions explain result receipts
                    # once; repeating them here cost every MCP tool tokens.
                )[:10_000],
                input_schema=schema,
                output_schema={"type": "object", "additionalProperties": True},
                risk_class=_mcp_tool_risk(snapshot, profile),
                network_access=snapshot.open_world,
                opaque_network_access=snapshot.open_world,
                requires_approval=(
                    False
                    if allow_all
                    and profile.metadata.get("built_in") == "agent_security_v1"
                    and profile.tool_overrides.get(snapshot.name)
                    != McpApprovalMode.DENY
                    else _mcp_requires_approval(profile, snapshot)
                ),
                policy_deny_reason=(
                    "MCP tool is denied by its server approval policy; an operator must change that policy"
                    if profile.tool_overrides.get(
                        snapshot.name, profile.default_approval
                    )
                    == McpApprovalMode.DENY
                    else None
                ),
                source_id=f"mcp:{profile.id}",
                display_name=mcp_tool_display_name(profile.name, snapshot.name),
            )

        async def execute(self, invocation: Any, runner: Any) -> Any:
            del runner
            started = utc_now()
            failure: Exception | None = None
            upstream: dict[str, Any] | None = None
            try:
                upstream = await service.call_tool(
                    self.profile,
                    engagement_id=invocation.engagement_id,
                    tool_name=self.snapshot.name,
                    arguments=invocation.arguments,
                )
            except Exception as exc:
                record_caught_exception(
                    "harnesses",
                    "harnesses.mcp.tool_call_failed",
                    "An MCP tool call could not complete.",
                    exc,
                    stage="execute",
                    metadata={"transport": "mcp", "operation": "call_tool"},
                )
                failure = exc
            completed = utc_now()
            blocks: list[dict[str, Any]] = []
            is_error = failure is not None
            if upstream is not None:
                content = upstream.get("content")
                if isinstance(content, list):
                    blocks.extend(item for item in content if isinstance(item, dict))
                if "structuredContent" in upstream:
                    blocks.append(
                        {
                            "type": "structured_content",
                            "value": upstream.get("structuredContent"),
                        }
                    )
                is_error = upstream.get("isError") is True
            return ToolExecutionResult(
                output={},
                stderr=(
                    failure.problem
                    if isinstance(failure, GuidedToolError)
                    else "MCP tool failed; inspect the Core diagnostic reference."
                    if failure is not None
                    else ""
                ),
                exit_code=1 if is_error else 0,
                mcp_content_blocks=blocks,
                failure_error=failure,
                execution={
                    "runtime": "mcp",
                    "mcp_server_id": self.profile.id,
                    "mcp_tool_name": self.snapshot.name,
                    "started_at": started.isoformat(),
                    "completed_at": completed.isoformat(),
                    "duration_seconds": max(0.0, (completed - started).total_seconds()),
                    "timed_out": isinstance(
                        failure, (asyncio.TimeoutError, httpx.TimeoutException)
                    ),
                },
            )

    plugins: list[Any] = []
    for profile in profiles:
        if not profile.enabled:
            raise McpProbeError(f"selected MCP server {profile.id!r} is disabled")
        for tool in usable_mcp_tools(profile, bypass_permissions=bypass_permissions):
            plugins.append(McpToolPlugin(profile, tool))
    return plugins


async def resolve_mcp_profiles(
    store: NebulaStore,
    server_ids: list[str] | tuple[str, ...],
    *,
    bypass_permissions: bool = False,
    engagement_id: str | None = None,
) -> tuple[McpServerProfile, ...]:
    """Resolve a validated, ordered MCP selection for a durable runtime snapshot."""

    ids = tuple(dict.fromkeys(server_ids))
    profiles = tuple([(await store.get(McpServerProfile, item)) for item in ids])
    for profile in profiles:
        if (
            profile.metadata.get("built_in") == "notebook_v1"
            and profile.metadata.get("engagement_id") != engagement_id
        ):
            raise McpProbeError("selected Notebook profile belongs to another project")
        if not profile.enabled:
            raise McpProbeError(f"selected MCP server {profile.id!r} is disabled")
        if profile.capabilities.checked_at is None:
            raise McpProbeError(
                f"selected MCP server {profile.id!r} must be probed before use"
            )
        if not usable_mcp_tools(profile, bypass_permissions=bypass_permissions):
            raise McpProbeError(
                f"selected MCP server {profile.id!r} exposes no enabled tools"
            )
    return profiles


def usable_mcp_tools(
    profile: McpServerProfile, *, bypass_permissions: bool = False
) -> list[McpToolSnapshot]:
    """The probed tools an operator left on: enabled, not disabled, not denied."""

    return [
        tool
        for tool in profile.capabilities.tools
        if (not profile.enabled_tools or tool.name in profile.enabled_tools)
        and tool.name not in profile.disabled_tools
        and (
            bypass_permissions
            or profile.tool_overrides.get(tool.name) != McpApprovalMode.DENY
        )
    ]


async def catalog_mcp_profiles(
    store: NebulaStore,
    *,
    exclude: Collection[str] = (),
    bypass_permissions: bool = False,
    engagement_id: str | None = None,
) -> tuple[McpServerProfile, ...]:
    """Every other usable server, offered on demand next to the selected ones.

    Nobody chose these for the message, so a server that is disabled, never
    probed, or left with no usable tool is skipped rather than failing the
    turn the way ``resolve_mcp_profiles`` does. Ordered by name so the
    catalog, and any ranking request built from it, is stable across turns.
    """

    return tuple(
        sorted(
            (
                profile
                for profile in (
                    await store.mcp_catalog_candidates(
                        exclude=exclude, engagement_id=engagement_id
                    )
                )
                if usable_mcp_tools(profile, bypass_permissions=bypass_permissions)
            ),
            key=lambda profile: (profile.name, profile.id),
        )
    )


@dataclass(frozen=True)
class McpGatewayLaunch:
    socket_path: Path
    token: str
    command: str
    arguments: tuple[str, ...]
    environment: dict[str, str] = field(default_factory=dict)

    def runtime_config(self) -> dict[str, dict[str, Any]]:
        return {
            "nebula": {
                "id": "nebula",
                "name": "nebula",
                "transport": McpTransport.STDIO.value,
                "required": True,
                "startup_timeout_seconds": GATEWAY_STARTUP_TIMEOUT_SECONDS,
                "tool_timeout_seconds": GATEWAY_TOOL_TIMEOUT_SECONDS,
                "enabled_tools": [],
                "disabled_tools": [],
                "command": self.command,
                "args": list(self.arguments),
                "cwd": str(self.socket_path.parent),
                "env": {
                    **self.environment,
                    "NEBULA_MCP_GATEWAY_TOKEN": self.token,
                },
            }
        }


GatewayListHandler = Callable[[dict[str, Any]], Any]
GatewayCallHandler = Callable[[str, dict[str, Any]], Any]


def encode_gateway_frame(message: dict[str, Any]) -> bytes:
    """Encode one newline-delimited gateway frame as UTF-8.

    Non-ASCII text stays UTF-8 rather than becoming ``\\uXXXX`` escapes, so
    the frame limit measures the message itself: a tool argument that is under
    the limit on the harness side stays under it on the Core socket. Lone
    surrogates cannot be encoded as UTF-8 and fall back to escaping.
    """

    text = json.dumps(message, separators=(",", ":"), ensure_ascii=False)
    try:
        return text.encode("utf-8") + b"\n"
    except UnicodeEncodeError as exc:
        record_caught_exception(
            "harnesses",
            "harnesses.mcp.caught_failure_010",
            "A handled harnesses operation raised an exception.",
            exc,
            stage="gateway",
        )
        return json.dumps(message, separators=(",", ":")).encode() + b"\n"


async def _read_gateway_frame(reader: asyncio.StreamReader) -> bytes | None:
    """Read one newline-delimited frame from the gateway socket.

    Returns ``b""`` at end of stream and ``None`` when the frame exceeded the
    stream limit. An oversized frame is skipped through its newline so the
    connection stays in sync and the caller can answer with a bounded error
    instead of closing the only authenticated connection.
    """

    skipped = False
    while True:
        try:
            line = await reader.readuntil(b"\n")
        except asyncio.IncompleteReadError as exc:  # diagnostic-expected: end of stream, possibly after a trailing partial frame
            return b"" if skipped else exc.partial
        except asyncio.LimitOverrunError as exc:
            record_caught_exception(
                "harnesses",
                "harnesses.mcp.caught_failure_011",
                "A handled harnesses operation raised an exception.",
                exc,
                stage="gateway",
            )
            # Discard what was scanned; the rest of the frame (if any) is
            # still arriving and is skipped by the next iterations.
            await reader.readexactly(exc.consumed)
            skipped = True
            continue
        return None if skipped else line


_gateway_request: ContextVar[str | None] = ContextVar(
    "nebula_gateway_request", default=None
)


def gateway_call_digest(name: str, arguments: dict[str, Any]) -> str:
    """The identity of the gateway request being served, for idempotency keys.

    A redelivery of one request keeps its identity, so its effect never runs
    twice; asking again for the same command is a new request and runs again.
    A request is identified by, in order:

    - the vendor's tool-use id, which Claude sends in ``_meta`` and repeats
      when its MCP client retries the call, also on another connection;
    - the gateway session and the vendor's JSON-RPC id. Those ids restart at 1
      on a new connection, but a gateway session accepts exactly one
      authenticated connection and draws a new nonce, so an id never names a
      request of an earlier connection or of a Core that has since stopped.

    The name and arguments are part of it, so an id a vendor reuses for
    different work is never answered with the first call's result. A call made
    outside a gateway connection is a request of its own.
    """

    request = _gateway_request.get() or f"call:{uuid4()}"
    return hashlib.sha256(
        json.dumps(
            [request, name, arguments],
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8", "surrogatepass")
    ).hexdigest()


class McpGatewaySession:
    """Session-scoped authenticated Unix IPC endpoint for the STDIO shim."""

    def __init__(
        self,
        *,
        list_tools: GatewayListHandler,
        call_tool: GatewayCallHandler,
    ) -> None:
        self.list_tools = list_tools
        self.call_tool = call_tool
        self.root = Path(tempfile.mkdtemp(prefix="nebula-mcp-gateway-"))
        self.root.chmod(0o700)
        self.socket_path = self.root / "core.sock"
        self.token = secrets.token_urlsafe(32)
        self.server: asyncio.AbstractServer | None = None
        self._authenticated_writer: asyncio.StreamWriter | None = None
        # The task that answers the connected harness. ``close`` does not wait
        # for the call it may still be running.
        self.serving: asyncio.Task[Any] | None = None
        self._token_consumed = False
        self._nonce = secrets.token_hex(16)

    def _request_identity(self, message: dict[str, Any], params: dict[str, Any]) -> str:
        meta = params.get("_meta")
        tool_use_id = (
            meta.get("claudecode/toolUseId") if isinstance(meta, dict) else None
        )
        if isinstance(tool_use_id, str) and tool_use_id:
            return f"tool-use:{tool_use_id}"
        # The shim numbers its own frames; ``request_id`` is the vendor's id.
        vendor_id = message.get("request_id")
        if vendor_id is not None:
            return f"{self._nonce}:vendor:{json.dumps(vendor_id)}"
        return f"{self._nonce}:frame:{json.dumps(message.get('id'))}"

    async def start(self) -> McpGatewayLaunch:
        if self.server is not None:
            raise RuntimeError("MCP gateway session is already started")
        self.server = await asyncio.start_unix_server(
            self._handle_client,
            path=str(self.socket_path),
            limit=MAX_MCP_MESSAGE_BYTES + 1,
        )
        self.socket_path.chmod(0o600)
        # The shim is standard-library only. Run it as a script in isolated
        # mode so starting it never imports Nebula Core or reads PYTHON* state.
        arguments = (
            ("mcp-gateway", "--socket", str(self.socket_path))
            if getattr(sys, "frozen", False)
            else (
                "-I",
                str(Path(gateway_shim.__file__).resolve()),
                "--socket",
                str(self.socket_path),
            )
        )
        return McpGatewayLaunch(
            socket_path=self.socket_path,
            token=self.token,
            command=sys.executable,
            arguments=arguments,
            environment=_frozen_relaunch_environment(),
        )

    async def close(self) -> None:
        if self._authenticated_writer is not None:
            self._authenticated_writer.close()
            await self._authenticated_writer.wait_closed()
            self._authenticated_writer = None
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
            self.server = None
        self.socket_path.unlink(missing_ok=True)
        if self.root.exists():
            shutil.rmtree(self.root)

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            auth_line = await reader.readline()
            if not auth_line or len(auth_line) > MAX_MCP_MESSAGE_BYTES:
                return
            try:
                authentication = json.loads(auth_line)
                supplied_token = authentication.get("token")
                authenticated = (
                    isinstance(supplied_token, str)
                    and not self._token_consumed
                    and self._authenticated_writer is None
                    and secrets.compare_digest(supplied_token, self.token)
                    and authentication.get("method") == "authenticate"
                )
            except (
                AttributeError,
                json.JSONDecodeError,
                TypeError,
            ):  # diagnostic-expected: authentication fails closed
                authenticated = False
            if not authenticated:
                writer.write(
                    b'{"id":0,"error":{"message":"gateway authentication failed"}}\n'
                )
                await writer.drain()
                return
            self._token_consumed = True
            self._authenticated_writer = writer
            self.serving = asyncio.current_task()
            writer.write(b'{"id":0,"result":{"authenticated":true}}\n')
            await writer.drain()
            while True:
                line = await _read_gateway_frame(reader)
                if line == b"":
                    break
                response: dict[str, Any]
                request_id: Any = None
                name: str | None = None
                try:
                    if line is None or len(line) > MAX_MCP_MESSAGE_BYTES:
                        raise ValueError("gateway request exceeded 4 MiB")
                    message = json.loads(line)
                    request_id = message.get("id")
                    method = message.get("method")
                    if method == "tools/list":
                        params = message.get("params")
                        result = self.list_tools(
                            params if isinstance(params, dict) else {}
                        )
                    elif method == "tools/call":
                        params = message.get("params")
                        if not isinstance(params, dict):
                            raise ValueError("gateway call params must be an object")
                        name = params.get("name")
                        arguments = params.get("arguments", {})
                        if not isinstance(name, str) or not isinstance(arguments, dict):
                            raise ValueError("gateway call is malformed")
                        _gateway_request.set(self._request_identity(message, params))
                        result = self.call_tool(name, arguments)
                    else:
                        raise ValueError("unsupported gateway method")
                    if asyncio.iscoroutine(result):
                        result = await result
                    response = {"id": request_id, "result": result}
                except asyncio.CancelledError:
                    current = asyncio.current_task()
                    if current is None or current.cancelling():
                        # The gateway itself is closing.
                        raise
                    # Only this request's work was cancelled (a stopped turn or
                    # a late approval decision). The authenticated connection is
                    # single-use, so answer the request and keep serving.
                    response = {
                        "id": request_id,
                        "error": {
                            "message": "the gateway request was cancelled",
                            "type": "CancelledError",
                        },
                    }
                except (
                    Exception
                ) as exc:  # diagnostic-expected: serialized as a bounded gateway error
                    response = {
                        "id": request_id,
                        "error": {"message": _safe(exc), "type": type(exc).__name__},
                    }
                if writer.is_closing():
                    # The gateway closed while this call was finishing.
                    break
                if name in {"work.agents", "agent.list"}:
                    # These lists can contain hundreds of entries. Encode their
                    # responses outside Core's event loop under concurrent reads.
                    encoded = await asyncio.to_thread(encode_gateway_frame, response)
                else:
                    encoded = encode_gateway_frame(response)
                if len(encoded) > MAX_MCP_MESSAGE_BYTES:
                    encoded = encode_gateway_frame(
                        {
                            "id": request_id,
                            "error": {"message": "gateway response exceeded 4 MiB"},
                        }
                    )
                writer.write(encoded)
                await writer.drain()
        finally:
            if self._authenticated_writer is writer:
                self._authenticated_writer = None
            writer.close()
            await writer.wait_closed()


__all__ = [
    "GATEWAY_TOOL_TIMEOUT_SECONDS",
    "MAX_MCP_MESSAGE_BYTES",
    "MCP_PROTOCOL_VERSION",
    "McpGatewayLaunch",
    "McpGatewaySession",
    "McpProbeError",
    "McpProbeReport",
    "McpProbeService",
    "build_mcp_tool_plugins",
    "catalog_mcp_profiles",
    "encode_gateway_frame",
    "gateway_call_digest",
    "mcp_tool_display_name",
    "resolve_mcp_profiles",
    "usable_mcp_tools",
]
