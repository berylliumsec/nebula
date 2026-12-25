"""Stateless authentication shared by replaceable API and execution boundaries."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
import hashlib
import hmac
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Request, WebSocket, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.requests import HTTPConnection

from .domain import PairedDeviceSession, utc_now
from .process_results import parse_process_results_actor
from .storage import NebulaStore, NotFoundError, RevisionConflict
from .storage_sender import parse_storage_source_actor

bearer = HTTPBearer(auto_error=False)
_runtime_principal: ContextVar[str | None] = ContextVar(
    "nebula_runtime_principal", default=None
)


@contextmanager
def runtime_principal(actor: str) -> Iterator[None]:
    """Bind an already-authenticated durable actor, never a public header.

    The execution adapter separately revalidates the durable device record and
    uses this context only while invoking Core. No raw credential is retained.
    """
    if (
        actor != "operator"
        and not (
            actor.startswith("device:")
            and 7 < len(actor) <= 200
            and not any(character in actor for character in "\x00\r\n")
        )
        and parse_storage_source_actor(actor) is None
        and parse_process_results_actor(actor) is None
    ):
        raise ValueError("runtime principal must identify an authenticated Core actor")
    token = _runtime_principal.set(actor)
    try:
        yield
    finally:
        _runtime_principal.reset(token)


def current_runtime_principal() -> str | None:
    """The durable actor bound to the request this execution worker is running."""
    return _runtime_principal.get()


def secret_matches(candidate: str | None, expected: str | None) -> bool:
    """Constant-time equality that survives non-ASCII credential text.

    Starlette decodes header and cookie values as latin-1 and
    ``hmac.compare_digest`` raises ``TypeError`` for ``str`` operands outside
    ASCII, so a stray byte in ``Authorization``, ``Origin`` or the CSRF token
    turned the normal 401/403 into an unhandled 500 (and a pre-accept crash on
    every websocket). Comparing UTF-8 bytes keeps the constant-time property
    and simply reports a mismatch.
    """

    if candidate is None or expected is None:
        return False
    return hmac.compare_digest(
        candidate.encode("utf-8", "surrogateescape"),
        expected.encode("utf-8", "surrogateescape"),
    )


def _device_token_digest(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


class CoreAuthentication:
    bearer = bearer

    def __init__(
        self,
        store: NebulaStore,
        token: str,
        *,
        allow_unauthenticated: bool = False,
        clock: Callable[[], datetime] = utc_now,
        secrets_equal: Callable[[str | None, str | None], bool] = secret_matches,
    ):
        self.store, self.token = store, token
        self.allow_unauthenticated = allow_unauthenticated
        self.clock, self.secrets_equal = clock, secrets_equal
        self._device_viewers: dict[str, set[asyncio.Event]] = {}

    @contextmanager
    def watch_device(self, raw_token: str, ended: asyncio.Event) -> Iterator[None]:
        """Set ``ended`` if this process revokes the token's device meanwhile."""
        digest = _device_token_digest(raw_token)
        viewers = self._device_viewers.setdefault(digest, set())
        viewers.add(ended)
        try:
            yield
        finally:
            viewers.discard(ended)
            if not viewers and self._device_viewers.get(digest) is viewers:
                del self._device_viewers[digest]

    def device_revoked(self, device: PairedDeviceSession) -> None:
        """End the open viewers of a device whose revocation has been saved."""
        for ended in self._device_viewers.get(device.token_sha256, ()):
            ended.set()

    async def device_for_token(
        self, raw_token: str | None
    ) -> PairedDeviceSession | None:
        if raw_token:
            digest = _device_token_digest(raw_token)
            # Look up the hash, never a bounded scan of older sessions.
            device = await self.store.find_entity(
                PairedDeviceSession, "token_sha256", digest
            )
        else:
            actor = _runtime_principal.get()
            if actor is None or not actor.startswith("device:"):
                return None
            try:
                device = await self.store.get(
                    PairedDeviceSession, actor.removeprefix("device:")
                )
            except NotFoundError:
                # diagnostic-expected: a removed paired device is unauthenticated; other storage failures propagate.
                return None
        if device is None:
            return None
        now = self.clock()
        if (
            device.revoked_at is not None
            or now >= device.idle_expires_at
            or now >= device.absolute_expires_at
        ):
            return None
        return device

    async def cookie_websocket_authenticated(self, websocket: WebSocket) -> bool:
        device = await self.device_for_token(websocket.cookies.get("nebula_device"))
        host = websocket.headers.get("host", "")
        origin = websocket.headers.get("origin", "")
        parsed = urlsplit(f"//{host}")
        scheme = "https" if websocket.url.scheme == "wss" else "http"
        return bool(
            device
            and host
            and parsed.hostname
            and not parsed.username
            and not parsed.password
            and origin
            and self.secrets_equal(origin, f"{scheme}://{host}")
        )

    def presents_operator_token(self, connection: HTTPConnection) -> bool:
        """Whether a request carries the operator token. It authorizes nothing:
        the stable listener uses it only to choose forwarding capacity, and the
        receiving worker still runs `require_auth` in full."""
        if self.allow_unauthenticated:
            return True
        scheme, _, token = connection.headers.get("authorization", "").partition(" ")
        return scheme.lower() == "bearer" and self.secrets_equal(token, self.token)

    async def require_bearer_auth(
        self,
        credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    ) -> str:
        if (
            credentials is None
            or credentials.scheme.lower() != "bearer"
            or not self.secrets_equal(credentials.credentials, self.token)
            # Only the operator, never a device, storage source or command principal.
            or _runtime_principal.get() not in (None, "operator")
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="local bearer authentication required",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return credentials.credentials

    async def require_auth(
        self,
        request: Request,
        credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    ) -> str:
        if parse_storage_source_actor(_runtime_principal.get()) is not None:
            # A storage source authenticates only its own reports.
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="a storage source can only submit storage reports",
            )
        if parse_process_results_actor(_runtime_principal.get()) is not None:
            # A command's results key authenticates only its own results.
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="a command's results key can only submit its results",
            )
        if self.allow_unauthenticated:
            return "unauthenticated-local-mode"
        if (
            credentials is not None
            and credentials.scheme.lower() == "bearer"
            and self.secrets_equal(credentials.credentials, self.token)
        ):
            actor = _runtime_principal.get()
            if actor is not None and actor.startswith("device:"):
                # A pure lookup; the cookie path below may write its last use.
                with self.store.database.read_only():
                    device = await self.device_for_token(None)
                if device is None:
                    raise HTTPException(
                        status_code=401,
                        detail="the accepting device session expired or was revoked",
                    )
                request.state.auth_device_id = device.id
                return actor
            return credentials.credentials
        device = await self.device_for_token(request.cookies.get("nebula_device"))
        if device is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="valid bearer token required",
                headers={"WWW-Authenticate": "Bearer"},
            )
        request.state.auth_device_id = device.id
        host_header = request.headers.get("host", "")
        parsed_host = urlsplit(f"//{host_header}")
        if (
            not host_header
            or not parsed_host.hostname
            or parsed_host.username
            or parsed_host.password
            or parsed_host.path
            or parsed_host.query
            or parsed_host.fragment
        ):
            raise HTTPException(
                status_code=400, detail="invalid paired-device Host header"
            )
        expected_origin = f"{request.url.scheme}://{host_header}"
        origin = request.headers.get("origin")
        if origin and not self.secrets_equal(origin, expected_origin):
            raise HTTPException(
                status_code=403, detail="paired-device origin validation failed"
            )
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            csrf = request.headers.get("X-Nebula-CSRF")
            cookie_csrf = request.cookies.get("nebula_csrf")
            digest = hashlib.sha256((csrf or "").encode("utf-8")).hexdigest()
            if (
                not csrf
                or not cookie_csrf
                or not self.secrets_equal(csrf, cookie_csrf)
                or not self.secrets_equal(digest, device.csrf_sha256)
            ):
                raise HTTPException(
                    status_code=403, detail="paired-device CSRF validation failed"
                )
            if not origin:
                raise HTTPException(
                    status_code=403, detail="paired-device mutation requires Origin"
                )
        now = self.clock()
        if (now - device.last_used_at).total_seconds() >= 300:
            try:
                await self.store.update(
                    PairedDeviceSession,
                    device.id,
                    {
                        "last_used_at": now,
                        "idle_expires_at": min(
                            now + timedelta(days=30), device.absolute_expires_at
                        ),
                    },
                    expected_revision=device.revision,
                )
            except RevisionConflict:
                # diagnostic-expected: usually a parallel request recorded this use first.
                # The device may instead have been revoked or changed since it
                # was checked, so its current record decides, never the old one.
                current = await self.device_for_token(
                    request.cookies.get("nebula_device")
                )
                if (
                    current is None
                    or current.id != device.id
                    or not self.secrets_equal(current.csrf_sha256, device.csrf_sha256)
                ):
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="the paired device session changed, expired or was revoked",
                        headers={"WWW-Authenticate": "Bearer"},
                    ) from None
        return f"device:{device.id}"
