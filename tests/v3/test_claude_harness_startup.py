"""A Claude start that is stopped half way leaves no CLI process behind."""

import asyncio
import sys
from pathlib import Path

import pytest

from nebula.v3 import harnesses
from nebula.v3.domain import HarnessKind, HarnessProfile, HarnessSession
from nebula.v3.harnesses import AdapterOpenRequest, ClaudeAgentSdkAdapter
from tests.v3.async_test_support import anyio_backend as anyio_backend

pytestmark = pytest.mark.anyio

# Speaks enough of the CLI's control protocol to connect; its gateway never
# becomes ready, so the start waits for it.
CLI = f"""#!{sys.executable}
import json, os, pathlib, sys
if "-v" in sys.argv or "--version" in sys.argv:
    print("2.1.0 (Claude Code)")
    sys.exit()
for line in sys.stdin:
    message = json.loads(line)
    if message.get("type") != "control_request":
        continue
    status = message["request"]["subtype"] == "mcp_status"
    answer = {{"mcpServers": [{{"name": "nebula", "status": "pending"}}]}}
    print(json.dumps({{"type": "control_response", "response": {{
        "subtype": "success", "request_id": message["request_id"],
        "response": answer if status else {{}}}}}}), flush=True)
    if status:
        pathlib.Path(__file__).with_name("pid").write_text(str(os.getpid()))
"""


def _running(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except FileNotFoundError:
        return False


@pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")
@pytest.mark.parametrize("how", ["stop", "time limit"])
async def test_a_stopped_start_ends_the_cli(tmp_path, monkeypatch, how):
    cli, pid_file = tmp_path / "claude", tmp_path / "pid"
    cli.write_text(CLI)
    cli.chmod(0o755)
    if how == "time limit":
        monkeypatch.setattr(harnesses, "HARNESS_STARTUP_TIMEOUT_SECONDS", 3.0)
    profile = HarnessProfile(
        name="Claude",
        kind=HarnessKind.CLAUDE_AGENT_SDK,
        executable=str(cli),
        default_model="synthetic",
    )

    async def permission(_request):
        raise AssertionError("no tool runs during a start")

    opening = asyncio.create_task(
        ClaudeAgentSdkAdapter().open(
            AdapterOpenRequest(
                profile=profile,
                session=HarnessSession(
                    engagement_id="synthetic",
                    harness_profile_id=profile.id,
                    model="synthetic",
                ),
                workspace=tmp_path,
                mcp_profiles=(),
                credential_store=None,
                permission_handler=permission,
                gateway_config={
                    "nebula": {
                        "transport": "stdio",
                        "command": "/bin/true",
                        "args": [],
                        "env": {},
                        "required": True,
                        "startup_timeout_seconds": 30.0,
                    }
                },
            )
        )
    )
    async with asyncio.timeout(20):
        while not (pid_file.exists() and pid_file.read_text()):
            assert not opening.done(), opening
            await asyncio.sleep(0.05)
    pid = int(pid_file.read_text())
    if how == "stop":
        opening.cancel()
    with pytest.raises((asyncio.CancelledError, Exception)):
        await asyncio.wait_for(opening, timeout=30)
    assert not _running(pid)
