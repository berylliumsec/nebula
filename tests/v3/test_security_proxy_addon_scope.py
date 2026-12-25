"""The sidecar addon authorizes the server it contacts, not a spoofed name.

mitmproxy is not a Core dependency, so the flow objects below reproduce the
documented attributes the addon reads: ``host``/``port`` are the destination,
``pretty_url`` prefers the Host header. ``test_agent_security_proxy.py`` runs
the same cases through a real mitmdump when the sidecar is staged.
"""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from nebula.v3.browser_security import BrowserSecurityService, BrowserWorkflowError
from nebula.v3.domain import RiskClass, ScopePolicy
from tests.v3.async_test_support import anyio_backend as anyio_backend

pytestmark = pytest.mark.anyio
SCOPE = ScopePolicy(
    engagement_id="e", allowed_domains=["in.test", "also.test"], allowed_ports=[443]
)


class Headers(dict):
    def __init__(self, pairs=()):
        self.pairs = list(pairs)

    def get_all(self, name):
        return [value for key, value in self.pairs if key.lower() == name.lower()]

    def get(self, name, default=None):
        return next(iter(self.get_all(name)), default)

    def items(self):
        return self.pairs

    def clear(self):
        self.pairs = []

    def add(self, name, value):
        self.pairs.append((name, value))


class Request:
    method = "GET"
    scheme = "https"
    port = 443
    path = "/secret"
    raw_content = b""
    timestamp_start = 0

    def __init__(self, host, hosts=(), authority=""):
        self.host = host
        self.authority = authority
        self.headers = Headers(("Host", value) for value in hosts)

    @property
    def url(self):
        return f"https://{self.host}{self.path}"

    @url.setter
    def url(self, value):
        self.host = value.split("/")[2]
        if self.headers.get_all("Host"):
            self.headers = Headers([("Host", self.host)])

    @property
    def pretty_url(self):
        name = self.authority or self.headers.get("Host") or self.host
        return f"https://{name}{self.path}"


class Flow:
    id = "flow"
    error = None

    def __init__(self, host, hosts=(), authority="", sni=None):
        self.request = Request(host, hosts, authority)
        self.client_conn = SimpleNamespace(sni=sni)
        self.killed = False
        self.response = SimpleNamespace(
            status_code=200,
            headers=Headers(),
            raw_content=b"",
            http_version="HTTP/1.1",
            timestamp_end=None,
        )

    def kill(self):
        self.killed = True


@pytest.fixture
def addon(monkeypatch):
    package = ModuleType("mitmproxy")
    package.http = SimpleNamespace(HTTPFlow=Flow, Request=Request, Headers=Headers)
    monkeypatch.setitem(sys.modules, "mitmproxy", package)
    monkeypatch.setenv("NEBULA_SECURITY_FLOW_BRIDGE", "127.0.0.1:1")
    monkeypatch.setenv("NEBULA_SECURITY_FLOW_TOKEN", "synthetic")
    path = Path(__file__).parents[2] / "security-proxy" / "addon.py"
    spec = importlib.util.spec_from_file_location("security_proxy_addon", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    instance = module.AgentSecurityAddon()
    instance.calls = []
    instance.edit = None
    security = BrowserSecurityService(None)

    async def core(kind, value):
        instance.calls.append((kind, value))
        if kind == "authorize":
            try:
                security._require_in_scope(
                    SCOPE,
                    value["url"],
                    "agent_security.proxy.request",
                    RiskClass.NETWORK_ACTION,
                    native_scope_authority=True,
                )
            except BrowserWorkflowError as exc:
                raise module.CoreBridgeError(str(exc)) from exc
            return {"interception_enabled": instance.edit is not None}
        if kind == "intercept_start":
            return {"intercept_id": "i"}
        return {"exchange_id": "x"}

    async def decided(_intercept_id):
        return instance.edit

    instance._call = core
    instance._wait_for_decision = decided
    return instance


@pytest.mark.parametrize(
    ("flow", "allowed"),
    [
        (lambda: Flow("in.test", ["in.test"], sni="in.test"), True),
        (lambda: Flow("in.test", ["also.test"], sni="in.test"), True),
        # The server is outside the scope; only a name is inside it.
        (lambda: Flow("out.test", ["in.test"], sni="in.test"), False),
        (lambda: Flow("out.test", authority="in.test", sni="in.test"), False),
        # An in-scope front is asked for a server outside the scope.
        (lambda: Flow("in.test", ["out.test"], sni="in.test"), False),
        (lambda: Flow("in.test", ["in.test"], sni="out.test"), False),
        (lambda: Flow("in.test", ["in.test"], authority="out.test"), False),
        (lambda: Flow("in.test", ["out.test"], authority="in.test"), False),
        # Ambiguous names could be read differently by the server.
        (lambda: Flow("in.test", ["in.test", "also.test"]), False),
        (lambda: Flow("in.test", ["in.test@out.test"]), False),
    ],
)
async def test_request_and_response_scope_follow_the_real_destination(
    addon, flow, allowed
):
    request = flow()
    await addon.requestheaders(request)
    assert request.killed is not allowed

    response = flow()
    await addon.response(response)
    assert response.killed is not allowed
    recorded = [value["url"] for kind, value in addon.calls if kind == "exchange"]
    assert recorded == ([f"https://{response.request.host}/secret"] if allowed else [])


@pytest.mark.parametrize(
    "edit",
    [
        {"url": "https://out.test/secret", "headers": [("Host", "in.test")]},
        {"headers": [("Host", "out.test")]},
        {"method": "CONNECT"},
    ],
)
async def test_interception_edit_cannot_leave_the_scope(addon, edit):
    addon.edit = edit
    flow = Flow("in.test", ["in.test"], sni="in.test")
    await addon.requestheaders(flow)
    assert flow.killed
