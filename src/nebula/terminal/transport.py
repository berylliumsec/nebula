"""Shared paired-device transport; independent of Core and terminal rendering."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import ssl
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Generator, Iterator
from urllib.parse import quote
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import typer

from ..sse import SseDecoder


class ClientError(Exception):
    """An actionable failure that can be shown without a traceback."""


class ApiError(ClientError):
    def __init__(self, message: str, status: int, detail: Any = None):
        super().__init__(message)
        self.status = status
        self.detail = detail


# Core saves a project mutation durably, then answers 202 with a receipt when
# its execution owner has not replied within its own short wait. The GUI keeps
# reading that receipt's response for two minutes; the terminal does the same.
RECEIPT_WAIT_SECONDS = 120.0


class AcceptedRequest(ClientError):
    """Core saved the request, but its execution owner has not answered yet."""

    def __init__(self, command_id: str):
        super().__init__(
            "Core saved this request, but its execution owner has not answered "
            "yet. Nothing was resent; check the saved result before retrying."
        )
        self.command_id = command_id


# Core marks every answer on a receipt-following path, because some routes
# answer 202 as their final response: "pending" is a receipt or status to follow
# again; any other value is the answer itself or needs reconciliation.
REQUEST_STATE_HEADER = "x-nebula-request-state"


def accepted_receipt(response: httpx.Response) -> str | None:
    """Return Core's saved-request ID for a 202 receipt, not for other 202s."""
    if response.status_code != 202:
        return None
    marker = response.headers.get(REQUEST_STATE_HEADER, "").strip().lower()
    if marker and marker != "pending":
        return None
    try:
        body = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    receipt = body.get("receipt")
    header = response.headers.get("x-nebula-command-id")
    if body.get("state") == "accepted" and isinstance(receipt, dict):
        command = receipt.get("command_id")
    elif set(body) == {"state", "command_id"}:
        # Reading a saved response before its owner starts returns this shape.
        command = body.get("command_id")
    elif marker or (
        body.get("state") == "accepted" and isinstance(body.get("turn_id"), str)
    ):
        # A chat turn's saved acceptance precedes its stream; the replay names
        # its command only in the header. Older Cores do not mark it.
        command = header
    else:
        return None
    if not isinstance(command, str) or not command or (header and header != command):
        return None
    return command


# Reading a saved result can meet a busy or briefly unavailable Core. That is
# not an answer: the request stays saved under its ID, so keep waiting for it.
_NOT_YET_STATUSES = frozenset({429, 503})


def saved_result_pending(response: httpx.Response) -> bool:
    """Whether a read of a saved request's result has no result yet."""
    if accepted_receipt(response) is not None:
        return True
    marker = response.headers.get(REQUEST_STATE_HEADER, "").strip().lower()
    return response.status_code in _NOT_YET_STATUSES and marker in {"", "pending"}


def _retry_after(response: httpx.Response) -> float:
    try:
        value = float(response.headers.get("retry-after", "1"))
    except ValueError:
        value = 1.0
    return min(5.0, max(0.25, value))


def terminal_text(value: Any) -> str:
    text = str(value)
    text = re.sub(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)", "", text)
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", text)


CLIENT_SURFACE = "terminal"


def rejects_client_surface(response: httpx.Response, body: Any) -> bool:
    """True when a Core older than ``client_surface`` refused only that field.

    Such a Core rejects unknown request fields with a validation 422 before the
    chat handler runs, so no message or turn was saved and the turn can be sent
    once more without the field.
    """
    if (
        response.status_code != 422
        or not isinstance(body, dict)
        or "client_surface" not in body
    ):
        return False
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        # diagnostic-expected: an unreadable 422 is reported by check_response.
        return False
    return isinstance(detail, list) and any(
        isinstance(item, dict)
        and item.get("type") == "extra_forbidden"
        and list(item.get("loc") or [])[-1:] == ["client_surface"]
        for item in detail
    )


def without_client_surface(body: dict[str, Any]) -> dict[str, Any]:
    return {name: value for name, value in body.items() if name != "client_surface"}


# The request never left this client: no connection to Core was made for it.
UNSENT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
# How a supervisor Core answers a lookup for a request it never saved. A Core
# without saved requests answers its generic 404 instead, which proves nothing.
_REQUEST_NOT_SAVED = "Accepted request is unavailable"


class ClientSurfaceUnsupported(Exception):
    """Core predates ``client_surface``; nothing was saved for this request."""


def _tool_receipt(value: Any, depth: int = 0) -> dict[str, Any] | None:
    """Find a tool result object in a provider receipt or harness payload."""
    if depth > 3:
        return None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            # diagnostic-expected: plain tool text is not a structured receipt.
            return None
    if isinstance(value, list):
        for item in value:
            found = _tool_receipt(
                item.get("text") if isinstance(item, dict) else item, depth + 1
            )
            if found is not None:
                return found
        return None
    if not isinstance(value, dict):
        return None
    if "state" in value:
        return value
    for key in ("receipt", "result", "payload", "structuredContent", "content"):
        if key in value:
            found = _tool_receipt(value[key], depth + 1)
            if found is not None:
                return found
    return None


def browser_handoff_notice(payload: dict[str, Any]) -> str | None:
    """Say plainly when a finished tool only asked a web browser to act.

    Core refuses these handoffs for terminal turns; this keeps an older Core's
    receipt from reading as finished work.
    """
    receipt = _tool_receipt(payload)
    if receipt is None or receipt.get("state") != "pending_browser_apply":
        return None
    operation = (
        receipt.get("butler_operation")
        or payload.get("display_name")
        or payload.get("capability")
        or payload.get("tool_name")
        or payload.get("title")
        or "This action"
    )
    return terminal_text(
        f"{operation} needs the Nebula web app. The terminal cannot apply it, "
        "so nothing changed; open the project in the Nebula web app to finish it."
    )


def origin(value: str) -> str:
    try:
        parsed = urlsplit(value.strip())
        port = parsed.port
    except ValueError as exc:
        raise ClientError(
            "Use a Core origin such as https://nebula.example:8765."
        ) from exc
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/", "/api/v1", "/api/v1/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ClientError(
            "Use a Core HTTP(S) origin without credentials, a query or fragment."
        )
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    suffix = (
        f":{port}" if port and port != {"http": 80, "https": 443}[parsed.scheme] else ""
    )
    return f"{parsed.scheme}://{host}{suffix}"


def loopback(value: str) -> bool:
    host = urlsplit(value).hostname or ""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass
class Settings:
    path: Path
    data: dict[str, Any]
    core: str | None

    @property
    def entry(self) -> dict[str, Any]:
        return self.data.get("cores", {}).get(self.core, {})

    def save(self, entry: dict[str, Any] | None) -> None:
        self.data.setdefault("cores", {})
        if entry is None:
            self.data["cores"].pop(self.core, None)
            if self.data.get("active_core") == self.core:
                self.data["active_core"] = next(iter(self.data["cores"]), None)
        else:
            self.data["cores"][self.core] = entry
            self.data["active_core"] = self.core
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor, temporary = tempfile.mkstemp(prefix=".chat-", dir=self.path.parent)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(self.data, handle, indent=2)
                handle.write("\n")
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


def require_core(settings: Settings) -> str:
    if not settings.core:
        raise ClientError("Choose a Core with --core https://HOST:PORT, then run pair.")
    return settings.core


def check_response(response: httpx.Response, *, pairing: bool = False) -> None:
    if response.is_success:
        return
    if response.is_redirect:
        raise ClientError(
            "Core redirected the request. Use its final HTTPS origin and pair there."
        )
    try:
        detail = response.json().get("detail", "")
    except (ValueError, AttributeError):
        detail = ""
    if isinstance(detail, dict):
        detail = (
            detail.get("message")
            or detail.get("detail")
            or "Core rejected the supplied values."
        )
    elif isinstance(detail, list):
        detail = (
            "; ".join(
                ".".join(str(part) for part in item.get("loc", []))
                + ": "
                + str(item.get("msg", "Invalid value"))
                for item in detail
                if isinstance(item, dict)
            )
            or "Core rejected the supplied values."
        )
    if not isinstance(detail, str):
        detail = "Core rejected the supplied values."
    if response.status_code == 401 and not pairing:
        detail = "Pairing expired or was revoked. Run pair again for this Core."
    raise ApiError(
        f"Core ({response.status_code}): {terminal_text(detail)[:1500]}",
        response.status_code,
    )


class _MutationIdempotency(httpx.Auth):
    """Give each dispatched mutation an identity without replaying it."""

    def auth_flow(
        self, request: httpx.Request
    ) -> Generator[httpx.Request, httpx.Response, None]:
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            if "Idempotency-Key" not in request.headers:
                request.headers["Idempotency-Key"] = str(uuid4())
        yield request


def connection_options(
    settings: Settings,
    *,
    paired: bool = True,
    ca_cert: Path | None = None,
    allow_http: bool = False,
) -> dict[str, Any]:
    core = require_core(settings)
    entry = settings.entry if paired else {}
    if paired and not all(
        entry.get(key) for key in ("device_token", "csrf_token", "device_id")
    ):
        raise ClientError("This Core is not paired. Run pair first.")
    if core.startswith("http:") and not (allow_http or entry.get("allow_http")):
        raise ClientError(
            "Pairing requires HTTPS. For an explicitly enabled test LAN, use pair --allow-http."
        )
    certificate = ca_cert or entry.get("ca_cert")
    verification: ssl.SSLContext | bool = (
        ssl.create_default_context(cafile=str(certificate)) if certificate else True
    )
    headers = {"Origin": core, "User-Agent": "nebula-chat"}
    cookies = {}
    if paired:
        headers["X-Nebula-CSRF"] = entry["csrf_token"]
        cookies = {
            "nebula_device": entry["device_token"],
            "nebula_csrf": entry["csrf_token"],
        }
    return dict(
        base_url=core + "/api/v1/",
        auth=_MutationIdempotency(),
        headers=headers,
        cookies=cookies,
        verify=verification,
        follow_redirects=False,
        timeout=httpx.Timeout(30, read=90),
    )


@contextmanager
def connection(
    settings: Settings,
    *,
    paired: bool = True,
    ca_cert: Path | None = None,
    allow_http: bool = False,
) -> Iterator[httpx.Client]:
    with httpx.Client(
        **connection_options(
            settings, paired=paired, ca_cert=ca_cert, allow_http=allow_http
        )
    ) as client:
        yield client


def saved_response(
    client: httpx.Client,
    command: str,
    response: httpx.Response,
    *,
    wait: float = RECEIPT_WAIT_SECONDS,
) -> httpx.Response:
    """Read an accepted request's one saved result; never resend it (sync)."""
    deadline = time.monotonic() + wait
    while saved_result_pending(response):
        if time.monotonic() >= deadline:
            raise AcceptedRequest(command)
        time.sleep(_retry_after(response))
        response = client.get(f"runtime/requests/{key(command)}/response")
    return response


def request(client: httpx.Client, method: str, path: str, **kwargs: Any) -> Any:
    response = client.request(method, path, **kwargs)
    command = accepted_receipt(response)
    if command is not None:
        response = saved_response(client, command, response)
    check_response(response)
    return response.json() if response.content else None


@contextmanager
def user_errors() -> Iterator[None]:
    try:
        yield
    except (ClientError, OSError, httpx.HTTPError, ValueError) as exc:
        if isinstance(exc, httpx.HTTPError):
            message = "Cannot reach Core securely. Check its address, connection and CA certificate, then reconnect. No message was automatically retried."
        else:
            message = terminal_text(exc)
        typer.echo(message, err=True)
        raise typer.Exit(1) from exc


def key(value: Any) -> str:
    """Encode opaque identifiers and host paths as one URL component."""
    return quote(str(value), safe="")


class AsyncApi:
    """One exact-origin connection. Writes and submissions are never retried."""

    receipt_wait = RECEIPT_WAIT_SECONDS
    # Cleared once this Core refuses ``client_surface`` as an unknown field.
    client_surface_supported = True

    def __init__(
        self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None
    ):
        options = connection_options(settings)
        if transport is not None:
            options["transport"] = transport
        self.client = httpx.AsyncClient(**options)

    async def close(self) -> None:
        await self.client.aclose()

    async def request(self, method: str, path: str, **kwargs: Any) -> Any:
        if path.startswith(("/", "http:", "https:")):
            raise ClientError("Use a path within this Core's API.")
        response = await self.client.request(method, path, **kwargs)
        command = accepted_receipt(response)
        if command is not None:
            response = await self._saved_response(command, response)
        check_response(response)
        return response.json() if response.content else None

    async def saved_request(self, idempotency_key: str) -> dict[str, Any] | None:
        """Ask Core what became of one submission.

        Returns its saved status, ``{}`` when Core has no such request, or None
        when this Core cannot tell. ``refusal`` names why a saved request left
        no message, such as a refusal or a worker that stopped before saving.
        """
        try:
            saved = await self.request(
                "GET",
                "runtime/requests/lookup",
                params={"idempotency_key": idempotency_key},
            )
        except ApiError as exc:
            if exc.status != 404:
                raise
            # diagnostic-expected: Core answered; its detail says which 404 it is.
            return {} if _REQUEST_NOT_SAVED in str(exc) else None
        if not isinstance(saved, dict) or not isinstance(saved.get("command_id"), str):
            return None
        # A finished command can hold a refusal, so its state alone does not
        # say that the message exists. Only the answer's status is needed.
        async with self.client.stream(
            "GET", f"runtime/requests/{key(saved['command_id'])}/response"
        ) as response:
            if response.is_success:
                return saved
            await response.aread()
            try:
                check_response(response)
            except ApiError as exc:
                marker = response.headers.get(REQUEST_STATE_HEADER, "").strip().lower()
                if marker in {"", "pending"} and (
                    exc.status in {401, 429} or exc.status >= 500
                ):
                    # Core did not answer now; this is not the saved result.
                    raise
                return {**saved, "refusal": str(exc)}
        return saved

    async def _saved_response(
        self, command: str, response: httpx.Response
    ) -> httpx.Response:
        """Read the one saved result of an accepted request; never resend it."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.receipt_wait
        while saved_result_pending(response):
            if loop.time() >= deadline:
                raise AcceptedRequest(command)
            await asyncio.sleep(_retry_after(response))
            response = await self.client.get(
                f"runtime/requests/{key(command)}/response"
            )
        return response

    async def page(
        self, path: str, *, offset: int = 0, limit: int = 100, **params: Any
    ) -> list[dict[str, Any]]:
        return await self.request(
            "GET", path, params={**params, "offset": offset, "limit": limit}
        )

    async def events(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        on_key: Callable[[str], None] | None = None,
    ) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        """Stream one request's events.

        ``on_key`` receives the identity of each submission before it is sent,
        so a caller that loses the answer can ask Core about that exact request.
        """

        def headers(key: str | None = None) -> dict[str, str]:
            if on_key is None:
                return {}
            key = key or str(uuid4())
            on_key(key)
            return {"Idempotency-Key": key}

        if body is not None and not self.client_surface_supported:
            body = without_client_surface(body)
        try:
            async for item in self._events(
                method, path, body=body, params=params, headers=headers(idempotency_key)
            ):
                yield item
            return
        except ClientSurfaceUnsupported:
            # diagnostic-expected: an older Core refused only the new field
            # before saving anything; send the same turn once without it.
            assert body is not None
            self.client_surface_supported = False
        async for item in self._events(
            method,
            path,
            body=without_client_surface(body),
            params=params,
            # A Core that saved the refused request keeps its key.
            headers=headers(),
        ):
            yield item

    async def _events(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        # Core can spend minutes preparing a turn before acceptance; once
        # accepted its stream includes heartbeats. This is never a retry budget.
        command: str | None = None
        async with self.client.stream(
            method,
            path,
            params=params,
            timeout=httpx.Timeout(30, read=300),
            headers={"Accept": "text/event-stream", **(headers or {})},
            json=body,
        ) as response:
            if response.status_code == 202:
                await response.aread()
                command = accepted_receipt(response)
                delay = _retry_after(response)
            if command is None:
                await self._refuse_surface(response, body)
                async for item in self._frames(response):
                    yield item
                return
        # The request is saved on Core. Report that before waiting so the shell
        # never treats a slow execution owner as a lost, unsent message.
        yield "accepted", {"type": "accepted", "command_id": command}
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.receipt_wait
        while True:
            if loop.time() >= deadline:
                raise AcceptedRequest(command)
            await asyncio.sleep(delay)
            async with self.client.stream(
                "GET",
                f"runtime/requests/{key(command)}/response",
                params={"after": 0},
                timeout=httpx.Timeout(30, read=300),
                headers={"Accept": "text/event-stream"},
            ) as response:
                if response.status_code in {202, *_NOT_YET_STATUSES}:
                    await response.aread()
                    if saved_result_pending(response):
                        delay = _retry_after(response)
                        continue
                await self._refuse_surface(response, body)
                async for item in self._frames(response):
                    yield item
                return

    @staticmethod
    async def _refuse_surface(response: httpx.Response, body: Any) -> None:
        if response.status_code == 422:
            await response.aread()
            if rejects_client_surface(response, body):
                raise ClientSurfaceUnsupported

    async def _frames(
        self, response: httpx.Response
    ) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        if not response.is_success:
            await response.aread()
            check_response(response)
        decoder = SseDecoder()
        async for chunk in response.aiter_text():
            for event in decoder.feed(chunk):
                try:
                    payload = json.loads("\n".join(event.data))
                except ValueError as exc:
                    raise ClientError(
                        "Core sent an invalid stream. Review /status and /history before retrying."
                    ) from exc
                if not isinstance(payload, dict):
                    raise ClientError(
                        "Core sent an invalid stream object. Review /status."
                    )
                yield event.name or "message", payload
            if decoder.pending > 8 * 1024 * 1024:
                raise ClientError(
                    "Core sent an oversized stream frame. Reconnect and review /history."
                )
