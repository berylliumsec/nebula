"""A read that finds its SQL connection closed is retryable, a change is not."""

from fastapi import FastAPI, WebSocket
import httpx
import pytest
from sqlalchemy.exc import OperationalError, ProgrammingError

from nebula.v3.runtime_http import mount_read_outage


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("method", "error", "status"),
    [
        ("GET", OperationalError, 503),
        ("POST", OperationalError, 500),
        ("GET", ProgrammingError, 500),
    ],
)
async def test_first_read_after_an_outage_is_retryable(method, error, status):
    app = FastAPI()
    mount_read_outage(app)

    @app.api_route("/", methods=["GET", "POST"])
    async def route():
        raise error("SELECT 1", {}, Exception("connection closed"))

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://core") as client:
        answer = await client.request(method, "/")
    assert answer.status_code == status
    if status == 503:
        assert answer.json()["retryable"] and answer.headers["Retry-After"]


@pytest.mark.anyio
async def test_a_websocket_that_lost_its_database_reports_that_error():
    app = FastAPI()
    mount_read_outage(app)

    @app.websocket("/")
    async def route(websocket: WebSocket):
        raise OperationalError("SELECT 1", {}, Exception("connection closed"))

    scope = {"type": "websocket", "path": "/", "headers": [], "query_string": b""}
    with pytest.raises(OperationalError):
        await app(scope, None, None)


@pytest.fixture
def anyio_backend():
    return "asyncio"
