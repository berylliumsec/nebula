"""Claude plan limits read on demand through the CLI's ``get_usage`` control."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from contextlib import suppress
from typing import Any

from .domain import HarnessProfile
from .harnesses import HarnessTransportError, _scrubbed_claude_environment

CLAUDE_ACCOUNT_USAGE_TIMEOUT_SECONDS = 30
CLAUDE_ACCOUNT_USAGE_MAX_BYTES = 4_000_000


async def claude_cli_account_usage(
    cli: str, profile: HarnessProfile | None = None
) -> dict[str, Any]:
    """The CLI's ``get_usage`` control answer under the environment turns use.

    The CLI starts in stream-json control mode with no settings, plugins or
    MCP servers, answers ``initialize`` and ``get_usage``, and exits without
    a prompt, so the read starts no model turn and uses no plan allowance.
    ``skip_behaviors`` skips the CLI's scan of local transcripts.
    """

    environment = {
        **{key: value for key, value in os.environ.items() if key != "CLAUDECODE"},
        **_scrubbed_claude_environment(profile=profile),
    }
    requests = [
        {
            "type": "control_request",
            "request_id": "nebula-usage-initialize",
            "request": {"subtype": "initialize"},
        },
        {
            "type": "control_request",
            "request_id": "nebula-usage-read",
            "request": {"subtype": "get_usage", "skip_behaviors": True},
        },
    ]
    with tempfile.TemporaryDirectory(prefix="nebula-claude-usage-") as cwd:
        process = await asyncio.create_subprocess_exec(
            cli,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--verbose",
            "--setting-sources",
            "",
            "--strict-mcp-config",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            cwd=cwd,
            env=environment,
            limit=CLAUDE_ACCOUNT_USAGE_MAX_BYTES,
        )
        try:
            assert process.stdin is not None and process.stdout is not None
            process.stdin.write(
                "".join(json.dumps(item) + "\n" for item in requests).encode("utf-8")
            )
            await process.stdin.drain()
            received = 0
            async with asyncio.timeout(CLAUDE_ACCOUNT_USAGE_TIMEOUT_SECONDS):
                while True:
                    line = await process.stdout.readline()
                    if not line:
                        raise HarnessTransportError(
                            "The Claude CLI exited before it reported plan usage"
                        )
                    received += len(line)
                    if received > CLAUDE_ACCOUNT_USAGE_MAX_BYTES:
                        raise HarnessTransportError(
                            "The Claude CLI usage answer was too large"
                        )
                    try:
                        message = json.loads(line)
                    except json.JSONDecodeError:
                        # diagnostic-expected: the CLI may print non-JSON lines.
                        continue
                    response = (
                        message.get("response")
                        if isinstance(message, dict)
                        and message.get("type") == "control_response"
                        else None
                    )
                    if (
                        not isinstance(response, dict)
                        or response.get("request_id") != "nebula-usage-read"
                    ):
                        continue
                    if response.get("subtype") != "success":
                        raise HarnessTransportError(
                            "The Claude CLI could not report plan usage"
                        )
                    result = response.get("response")
                    if not isinstance(result, dict):
                        raise HarnessTransportError(
                            "The Claude CLI returned invalid plan usage"
                        )
                    return result
        except TimeoutError as exc:
            raise HarnessTransportError(
                "The Claude CLI did not report plan usage within "
                f"{CLAUDE_ACCOUNT_USAGE_TIMEOUT_SECONDS} s"
            ) from exc
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
            await process.wait()
