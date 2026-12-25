"""Every Core-wide request the UI sends must reach a process that serves it.

The public API worker routes a request to its project's worker. A request that
names no project has no such worker, so the host, the global SQL API or the API
worker itself has to serve it; otherwise the control always fails.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from starlette.routing import Match

from nebula.v3.api_worker import create_api_worker
from nebula.v3.runtime_coordination import RuntimeCoordination
from nebula.v3.runtime_delivery import RuntimeDelivery
from nebula.v3.runtime_host_settings import is_host_settings_route
from nebula.v3.runtime_global_api import RuntimeGlobalApi
from nebula.v3.runtime_vault import RuntimeVault
from nebula.v3.storage import NebulaStore
from nebula.v3.supervisor import RuntimeSupervisor
from tests.v3.test_runtime_coordination import location as location
from tests.v3.test_runtime_processes import _TOKEN, managed as managed

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


CLIENT = Path(__file__).parents[2] / "ui" / "src" / "api" / "client.ts"
_CALL = re.compile(r"\bthis\.request\w*")
# Requests whose project is in a body or query built elsewhere in the UI, so the
# call itself does not show it.
_NAMES_PROJECT_ELSEWHERE = {
    ("GET", "evidence"),
    ("GET", "setup/status"),
    ("GET", "workspace-folders"),
    ("POST", "workspace-folders"),
    ("POST", "chat/completions"),
    ("POST", "container-terminal/preflight"),
    ("POST", "container-terminal/sessions"),
    ("POST", "executions"),
    ("POST", "executions/preflight"),
    ("POST", "storage/sources"),
}
_PROJECT = re.compile(r"\b(?:engagement_?id|project_?id)\b", re.IGNORECASE)


def _balanced(source: str, start: int, opening: str, closing: str) -> int:
    """The index after the bracket that closes ``source[start]``."""

    depth, quote, index = 0, "", start
    while index < len(source):
        character = source[index]
        if quote:
            if character == "\\":
                index += 1
            elif character == quote:
                quote = ""
        elif character in "\"'`":
            quote = character
        elif character == opening:
            depth += 1
        elif character == closing and source[index - 1] != "=":
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    raise AssertionError("client.ts could not be read")


def _calls(source: str):
    """Each literal request as (method, path template, call text)."""

    for match in _CALL.finditer(source):
        index = match.end()
        if source[index] == "<":
            index = _balanced(source, index, "<", ">")
        if source[index] != "(":
            continue
        call = source[index : _balanced(source, index, "(", ")")]
        literal = re.match(r"\(\s*([\"'`])(.*?)\1", call, re.DOTALL)
        if literal is None:
            continue
        method = re.search(r"\bmethod:\s*\"([A-Z]+)\"", call)
        yield (method[1] if method else "GET"), literal[2], call


def _core_wide_requests() -> set[tuple[str, str]]:
    """The UI's requests that name neither a project nor a stored row."""

    requests = set()
    for method, template, call in _calls(CLIENT.read_text(encoding="utf-8")):
        # Drop the query, and a trailing expression that only adds one.
        path = re.sub(r"\?.*|(?<!/)\$\{.*", "", template, flags=re.DOTALL).strip("/")
        # An interpolated ID names a row, and that row's project owns the
        # request. A diagnostic reference names no row.
        diagnostic = path.startswith("diagnostics/")
        if not path or ("${" in path and not diagnostic) or _PROJECT.search(call):
            continue
        requests.add((method, re.sub(r"\$\{[^}]*\}", "err_reference", path)))
    return requests - _NAMES_PROJECT_ELSEWHERE


def _serves(routes, method: str, path: str) -> bool:
    """Whether a route written for this path exists, not one that takes any path."""

    for route in routes:
        matched, scope = route.matches(
            {"type": "http", "method": method, "path": path, "headers": []}
        )
        if matched != Match.FULL or "{path:path}" in getattr(
            route, "path", "{path:path}"
        ):
            continue
        # ``/things/{id}`` also matches ``/things/export`` but looks up a row.
        if all(
            value == "err_reference" for value in scope.get("path_params", {}).values()
        ):
            return True
    return False


async def test_every_core_wide_ui_request_has_an_owner(managed, tmp_path):
    supervisor = RuntimeSupervisor(managed.host, operator_token=_TOKEN)
    database = managed.database
    global_api = RuntimeGlobalApi(database)
    bootstrap, database._bootstrap = database._bootstrap, False
    try:
        worker = create_api_worker(
            NebulaStore(database),
            RuntimeDelivery(
                RuntimeCoordination(database), RuntimeVault(tmp_path / "payloads")
            ),
            operator_token=_TOKEN,
            project_for=None,
            upstream_for=None,
            global_api=global_api,
            dispose_database=False,
        )
    finally:
        database._bootstrap = bootstrap
    # Host Settings registers a path for more methods than it serves; its own
    # rule decides.
    supervisor_routes = [
        route
        for route in supervisor.http_api.routes
        if getattr(getattr(route, "endpoint", None), "__qualname__", "")
        != "HostSettings.mount.<locals>.request"
    ]
    requests = _core_wide_requests()
    assert len(requests) > 50, "the UI client could not be read"

    unowned = sorted(
        (method, path)
        for method, path in requests
        if not is_host_settings_route(method, "/api/v1/" + path)
        and not any(
            _serves(routes, method, "/api/v1/" + path)
            for routes in (supervisor_routes, global_api.app.routes, worker.routes)
        )
    )

    await global_api.close()
    assert unowned == []
