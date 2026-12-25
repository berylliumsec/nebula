"""mitmdump addon for one Core-owned, headless agent security session.

The addon has no Project policy of its own. Every outbound HTTP request,
redirect, and WebSocket handshake asks Core for a fresh scope decision. A lost
bridge fails closed. It sends bounded metadata to Core for durable capture.

Scope is decided on the address mitmproxy connects to. The Host header, the
HTTP/2 :authority, an absolute request target and the TLS server name are only
claims by the client: they never stand in for the destination, and each one
must be in scope as well, because a shared front can route on any of them.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
from urllib.parse import urlsplit

from mitmproxy import http


MAX_MESSAGE_BYTES = 1_500_000
MAX_HEADERS = 200
MAX_BODY_CAPTURE_BYTES = 1_048_576


class CoreBridgeError(RuntimeError):
    pass


def _url(scheme: str, host: str, port: int, path: str) -> str:
    # mitmproxy leaves an IPv6 address without the brackets a URL needs.
    name = f"[{host}]" if ":" in host else host
    if port != {"http": 80, "https": 443}.get(scheme):
        name = f"{name}:{port}"
    return f"{scheme}://{name}{path}"


def destination_url(request: http.Request) -> str:
    """The URL of the server mitmproxy will really contact."""
    path = "" if request.path == "*" else request.path
    return _url(request.scheme, request.host, request.port, path)


def _claimed_name(authority: str, default_port: int) -> tuple[str, int]:
    if not authority or any(
        character in "/?#@\\," or character.isspace() for character in authority
    ):
        raise CoreBridgeError("the request names no single server")
    parsed = urlsplit(f"//{authority}")
    if not parsed.hostname:
        raise CoreBridgeError("the request names no single server")
    return parsed.hostname, default_port if parsed.port is None else parsed.port


def claimed_urls(flow: http.HTTPFlow) -> list[str]:
    """URLs for the names the client gives the server, where they differ."""
    request = flow.request
    hosts = request.headers.get_all("Host")
    if len(hosts) > 1:
        raise CoreBridgeError("the request has more than one Host header")
    path = "" if request.path == "*" else request.path
    claims = {_claimed_name(value, request.port) for value in hosts}
    if request.authority:
        claims.add(_claimed_name(request.authority, request.port))
    if request.scheme == "https" and flow.client_conn.sni:
        claims.add((flow.client_conn.sni.lower(), request.port))
    claims.discard((request.host.lower(), request.port))
    return sorted(_url(request.scheme, host, port, path) for host, port in claims)


class AgentSecurityAddon:
    def __init__(self) -> None:
        self.address = os.environ["NEBULA_SECURITY_FLOW_BRIDGE"]
        self.token = os.environ["NEBULA_SECURITY_FLOW_TOKEN"]
        self.exchange_ids: dict[str, str] = {}

    async def _call(self, kind: str, value: dict) -> dict:
        host, port = self.address.rsplit(":", 1)
        if host != "127.0.0.1" or not port.isdigit():
            raise CoreBridgeError("invalid local Core bridge")
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, int(port)), 5
        )
        try:
            payload = (
                json.dumps(
                    {"token": self.token, "kind": kind, "value": value},
                    separators=(",", ":"),
                ).encode()
                + b"\n"
            )
            if len(payload) > MAX_MESSAGE_BYTES:
                raise CoreBridgeError("proxy flow metadata exceeded its limit")
            writer.write(payload)
            await asyncio.wait_for(writer.drain(), 5)
            line = await asyncio.wait_for(reader.readline(), 5)
            if not line or len(line) > MAX_MESSAGE_BYTES:
                raise CoreBridgeError("Core flow bridge did not answer")
            reply = json.loads(line)
            if not reply.get("ok") or not isinstance(reply.get("result"), dict):
                raise CoreBridgeError("Core refused the security flow")
            return reply["result"]
        finally:
            writer.close()
            await writer.wait_closed()

    @staticmethod
    def _headers(headers: http.Headers) -> dict[str, str]:
        return {
            name: value[:8192] for name, value in list(headers.items())[:MAX_HEADERS]
        }

    async def _body_artifact(
        self, content: bytes | None, direction: str, media_type: str | None
    ) -> str | None:
        if not content:
            return None
        try:
            result = await self._call(
                "body_artifact",
                {
                    "direction": direction,
                    "content_base64": base64.b64encode(
                        content[:MAX_BODY_CAPTURE_BYTES]
                    ).decode("ascii"),
                    "media_type": media_type,
                    "filename": f"{direction}-body.txt",
                    "truncated": len(content) > MAX_BODY_CAPTURE_BYTES,
                },
            )
            return result["artifact_id"]
        except (CoreBridgeError, KeyError):
            # Unsupported binary or compressed bodies remain metadata-only.
            return None

    async def _authorize(self, flow: http.HTTPFlow) -> dict:
        """Ask Core about the real destination, then every name it is given."""
        if flow.request.method == "CONNECT":
            raise CoreBridgeError("a request cannot become a tunnel")
        decision = await self._call("authorize", {"url": destination_url(flow.request)})
        for url in claimed_urls(flow):
            await self._call("authorize", {"url": url})
        return decision

    async def _wait_for_decision(self, intercept_id: str) -> dict | None:
        for _ in range(300):
            await asyncio.sleep(0.2)
            state = await self._call("intercept_poll", {"intercept_id": intercept_id})
            if state["state"] == "paused":
                continue
            if state["state"] != "forwarded":
                return None
            # Durable research records redact secrets. A redacted placeholder
            # must never be replayed as a real HTTP header value.
            if any(
                value.startswith("<redacted:") for _, value in state.get("headers", [])
            ):
                raise CoreBridgeError("redacted header edits cannot be forwarded")
            return state
        return None

    async def requestheaders(self, flow: http.HTTPFlow) -> None:
        try:
            decision = await self._authorize(flow)
            if decision.get("interception_enabled"):
                item = await self._call(
                    "intercept_start",
                    {
                        "transaction_id": f"{flow.id}:request",
                        "phase": "request",
                        "method": flow.request.method,
                        "url": destination_url(flow.request),
                        "headers": list(flow.request.headers.items())[:MAX_HEADERS],
                        "timeout_seconds": 60,
                    },
                )
                state = await self._wait_for_decision(item["intercept_id"])
                if state is None:
                    flow.kill()
                    return
                if state.get("method"):
                    flow.request.method = state["method"]
                if state.get("url"):
                    flow.request.url = state["url"]
                if state.get("headers"):
                    flow.request.headers.clear()
                    for name, value in state["headers"]:
                        flow.request.headers.add(name, value)
                # An edit can change the destination or a name; recheck both.
                await self._authorize(flow)
        except (CoreBridgeError, OSError, ValueError, TimeoutError, KeyError):
            flow.kill()

    async def response(self, flow: http.HTTPFlow) -> None:
        if flow.response is None or flow.error is not None:
            return
        try:
            request_url = destination_url(flow.request)
            decision = await self._authorize(flow)
            if decision.get("interception_enabled"):
                item = await self._call(
                    "intercept_start",
                    {
                        "transaction_id": f"{flow.id}:response",
                        "phase": "response",
                        "method": flow.request.method,
                        "url": request_url,
                        "status_code": flow.response.status_code,
                        "headers": list(flow.response.headers.items())[:MAX_HEADERS],
                        "timeout_seconds": 60,
                    },
                )
                state = await self._wait_for_decision(item["intercept_id"])
                if state is None:
                    flow.kill()
                    return
                if state.get("headers"):
                    flow.response.headers.clear()
                    for name, value in state["headers"]:
                        flow.response.headers.add(name, value)
            request_artifact_id = None
            response_artifact_id = None
            if decision.get("capture_bodies"):
                request_artifact_id = await self._body_artifact(
                    flow.request.raw_content,
                    "request",
                    flow.request.headers.get("content-type"),
                )
                response_artifact_id = await self._body_artifact(
                    flow.response.raw_content,
                    "response",
                    flow.response.headers.get("content-type"),
                )
            websocket = flow.response.status_code == 101 and (
                flow.request.headers.get("upgrade", "").lower() == "websocket"
            )
            version = flow.response.http_version
            protocol = (
                "h2"
                if version in {"HTTP/2", "HTTP/2.0"}
                else ("http/1.0" if version == "HTTP/1.0" else "http/1.1")
            )
            result = await self._call(
                "exchange",
                {
                    "method": flow.request.method,
                    "url": request_url,
                    "protocol": "websocket" if websocket else protocol,
                    "status_code": flow.response.status_code,
                    "request_headers": self._headers(flow.request.headers),
                    "response_headers": self._headers(flow.response.headers),
                    "request_bytes": len(flow.request.raw_content or b""),
                    "response_bytes": len(flow.response.raw_content or b""),
                    "request_body_artifact_id": request_artifact_id,
                    "response_body_artifact_id": response_artifact_id,
                    "duration_ms": max(
                        0,
                        int(
                            (flow.response.timestamp_end - flow.request.timestamp_start)
                            * 1000
                        ),
                    )
                    if flow.response.timestamp_end
                    else None,
                },
            )
            if websocket:
                self.exchange_ids[flow.id] = result["exchange_id"]
        except (CoreBridgeError, OSError, ValueError, TimeoutError, KeyError):
            flow.kill()

    async def websocket_message(self, flow: http.HTTPFlow) -> None:
        exchange_id = self.exchange_ids.get(flow.id)
        if exchange_id is None or flow.websocket is None or not flow.websocket.messages:
            flow.kill()
            return
        message = flow.websocket.messages[-1]
        content = message.content
        try:
            await self._call(
                "websocket_frame",
                {
                    "exchange_id": exchange_id,
                    "direction": "client" if message.from_client else "server",
                    "opcode": "text" if message.is_text else "binary",
                    "payload_preview": content[:2000].decode("utf-8", errors="replace"),
                    "payload_sha256": hashlib.sha256(content).hexdigest(),
                    "payload_bytes": len(content),
                    "truncated": len(content) > 2000,
                },
            )
        except (CoreBridgeError, OSError, ValueError, TimeoutError, KeyError):
            flow.kill()

    def websocket_end(self, flow: http.HTTPFlow) -> None:
        self.exchange_ids.pop(flow.id, None)


addons = [AgentSecurityAddon()]
