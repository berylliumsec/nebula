"""Claude CLI control reads: plan limits (``get_usage``) and the model catalog."""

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
    """The CLI's ``get_usage`` control answer; it uses no plan allowance.

    ``skip_behaviors`` skips the CLI's scan of local transcripts.
    """

    return await _claude_cli_control(
        cli,
        profile,
        [{"subtype": "initialize"}, {"subtype": "get_usage", "skip_behaviors": True}],
        subject="plan usage",
    )


async def claude_cli_initialize(
    cli: str, profile: HarnessProfile | None = None
) -> dict[str, Any]:
    """The CLI's ``initialize`` answer, which lists the account's models."""

    return await _claude_cli_control(
        cli, profile, [{"subtype": "initialize"}], subject="its models"
    )


async def _claude_cli_control(
    cli: str,
    profile: HarnessProfile | None,
    controls: list[dict[str, Any]],
    *,
    subject: str,
) -> dict[str, Any]:
    """The last control's answer under the environment turns use.

    The CLI starts in stream-json control mode with no settings, plugins or
    MCP servers, answers the controls, and exits without a prompt, so the read
    starts no model turn.
    """

    environment = {
        **{key: value for key, value in os.environ.items() if key != "CLAUDECODE"},
        **_scrubbed_claude_environment(profile=profile),
    }
    requests = [
        {
            "type": "control_request",
            "request_id": f"nebula-control-{index}",
            "request": control,
        }
        for index, control in enumerate(controls)
    ]
    answer_id = requests[-1]["request_id"]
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
                            f"The Claude CLI exited before it reported {subject}"
                        )
                    received += len(line)
                    if received > CLAUDE_ACCOUNT_USAGE_MAX_BYTES:
                        raise HarnessTransportError(
                            f"The Claude CLI answer for {subject} was too large"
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
                        or response.get("request_id") != answer_id
                    ):
                        continue
                    if response.get("subtype") != "success":
                        raise HarnessTransportError(
                            f"The Claude CLI could not report {subject}"
                        )
                    result = response.get("response")
                    if not isinstance(result, dict):
                        raise HarnessTransportError(
                            f"The Claude CLI returned an invalid answer for {subject}"
                        )
                    return result
        except TimeoutError as exc:
            raise HarnessTransportError(
                f"The Claude CLI did not report {subject} within "
                f"{CLAUDE_ACCOUNT_USAGE_TIMEOUT_SECONDS} s"
            ) from exc
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
            await process.wait()
