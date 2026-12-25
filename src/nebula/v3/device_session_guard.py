"""End a paired device's open viewers when its session ends.

Sockets and event streams authenticate once, when they open. Without this a
revoked or expired device would keep reading, and typing into a terminal, for
as long as it held the connection open.
"""

from __future__ import annotations

import asyncio
import base64
import binascii

from starlette.requests import HTTPConnection

from .authentication import CoreAuthentication
from .diagnostics import record_caught_exception

# Revoking in this process ends its viewers at once. This finds the sessions
# that expired or were revoked by another process.
CHECK_SECONDS = 5.0
CLOSE_REASON = "device access ended"


class DeviceSessionGuard:
    """ASGI middleware for connections that only a device cookie authorizes.

    The application sees an ordinary viewer disconnect, so work a viewer only
    watches keeps running. Bearer connections and other devices are untouched.
    """

    def __init__(
        self, app, *, authentication: CoreAuthentication, recheck: bool = True
    ) -> None:
        # The supervisor relays every viewer and handles revocation itself, so
        # it needs only the signal; the process behind it rechecks saved state.
        self.app, self.authentication, self.recheck = app, authentication, recheck

    def _device_cookie(self, scope) -> str | None:
        if scope["type"] not in {"http", "websocket"}:
            return None
        connection = HTTPConnection(scope)
        cookie = connection.cookies.get("nebula_device")
        if not cookie or self.authentication.presents_operator_token(connection):
            return None
        for protocol in scope.get("subprotocols") or ():
            if protocol.startswith("nebula.auth."):
                encoded = protocol.removeprefix("nebula.auth.")
                try:
                    supplied = base64.urlsafe_b64decode(
                        encoded + "=" * (-len(encoded) % 4)
                    ).decode("utf-8")
                except (ValueError, UnicodeDecodeError, binascii.Error):
                    # diagnostic-expected: not the operator token; the route decides.
                    continue
                if self.authentication.secrets_equal(
                    supplied, self.authentication.token
                ):
                    return None
        return cookie

    async def __call__(self, scope, receive, send) -> None:
        cookie = self._device_cookie(scope)
        if cookie is None:
            await self.app(scope, receive, send)
            return
        viewer = _Viewer(
            self.authentication, cookie, scope["type"], receive, send, self.recheck
        )
        with self.authentication.watch_device(cookie, viewer.ended):
            try:
                if viewer.websocket:
                    viewer.start_watching()
                await self.app(scope, viewer.receive, viewer.send)
            finally:
                await viewer.stop_watching()
            await viewer.finish()


class _Viewer:
    def __init__(self, authentication, cookie, kind, receive, send, recheck) -> None:
        self.authentication, self.cookie = authentication, cookie
        self.recheck = recheck
        self.websocket = kind == "websocket"
        self._receive, self._send = receive, send
        self.ended = asyncio.Event()
        self.streaming = False
        self.closed = False
        self._sending = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None

    def start_watching(self) -> None:
        # diagnostic-expected: records its own failed checks; joined in stop_watching.
        self._task = asyncio.create_task(self._watch(), name="device-session-watch")

    async def stop_watching(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def _watch(self) -> None:
        while not self.ended.is_set():
            try:
                await asyncio.wait_for(
                    self.ended.wait(), CHECK_SECONDS if self.recheck else None
                )
                break
            except TimeoutError:
                # diagnostic-expected: the wait is the interval between checks.
                pass
            try:
                if await self.authentication.device_for_token(self.cookie) is None:
                    self.ended.set()
            except Exception as error:
                # A failed read says nothing about the session; ask again.
                record_caught_exception(
                    "api",
                    "api.device_session.check_failed",
                    "Core could not check an open connection's device session.",
                    error,
                    stage="device-session",
                )
        await self.finish()

    async def receive(self):
        if self.ended.is_set():
            return self._disconnect()
        # diagnostic-expected: both waits are settled in this call's finally.
        message = asyncio.ensure_future(self._receive())
        # diagnostic-expected: paired with the message wait above.
        ended = asyncio.ensure_future(self.ended.wait())
        try:
            await asyncio.wait({message, ended}, return_when=asyncio.FIRST_COMPLETED)
            # Input that arrives with the revocation is not delivered.
            if self.ended.is_set():
                return self._disconnect()
            received = message.result()
            if received["type"].endswith(".disconnect"):
                self.closed = True
            return received
        finally:
            message.cancel()
            ended.cancel()
            await asyncio.gather(message, ended, return_exceptions=True)

    def _disconnect(self):
        if self.websocket:
            return {
                "type": "websocket.disconnect",
                "code": 4401,
                "reason": CLOSE_REASON,
            }
        return {"type": "http.disconnect"}

    async def send(self, message) -> None:
        async with self._sending:
            if self.websocket:
                if self.ended.is_set():
                    # What a server raises for a viewer that has gone.
                    raise OSError(CLOSE_REASON)
                self.closed = message["type"] == "websocket.close"
            elif message["type"] == "http.response.start":
                self.streaming = any(
                    name.lower() == b"content-type"
                    and value.lower().startswith(b"text/event-stream")
                    for name, value in message.get("headers", ())
                )
                if self.streaming:
                    self.start_watching()
            elif self.streaming:
                if self.ended.is_set():
                    return
                self.closed = not message.get("more_body", False)
            await self._send(message)

    async def finish(self) -> None:
        """Tell the client, once, that its access ended."""
        if not self.ended.is_set() or not (self.websocket or self.streaming):
            return
        async with self._sending:
            if self.closed:
                return
            self.closed = True
            await self._send(
                {"type": "websocket.close", "code": 4401, "reason": CLOSE_REASON}
                if self.websocket
                else {"type": "http.response.body", "body": b"", "more_body": False}
            )
