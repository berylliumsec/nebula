"""Optional site-defined guard for agent shell commands.

Agents run shell commands through Core (``run_command``,
``ssh.<host>.run_command``, Claude's native Bash), where vendor hooks never
see them. A host may name an executable that screens each command first:
``NEBULA_COMMAND_GUARD``, or else ``$XDG_CONFIG_HOME/nebula/command-guard``
(default ``~/.config/nebula/command-guard``). With neither, nothing runs.

The guard reads one JSON object on stdin, shaped like a PreToolUse hook input:
``{"tool_name": "Bash", "tool_input": {"command": ..., "cwd": ...},
"cwd": ...}``. Exit 2 refuses the command; its stderr is the reason the agent
sees. Exit 0 allows. A guard that cannot run, times out or exits otherwise
allows the command and is logged, so a broken guard never stops all work.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

GUARD_ENV = "NEBULA_COMMAND_GUARD"
TIMEOUT_SECONDS = 10.0
REFUSED_EXIT = 2


def guard_path() -> Path | None:
    configured = os.environ.get(GUARD_ENV)
    if configured is not None:
        return Path(configured) if configured.strip() else None
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    default = Path(base) / "nebula" / "command-guard"
    return default if default.exists() else None


async def command_guard_refusal(
    command: str, cwd: str | os.PathLike[str] | None
) -> str | None:
    """Return the guard's refusal reason, or None when the command may run."""

    script = guard_path()
    if script is None or not command.strip():
        return None
    directory = str(cwd or "/")
    payload = json.dumps(
        {
            "tool_name": "Bash",
            "tool_input": {"command": command, "cwd": directory},
            "cwd": directory,
        }
    )
    try:
        process = await asyncio.create_subprocess_exec(
            str(script),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            cwd="/",
        )
        try:
            _, stderr = await asyncio.wait_for(
                process.communicate(payload.encode()), TIMEOUT_SECONDS
            )
        except TimeoutError:
            process.kill()
            await process.wait()
            logger.warning("command guard %s timed out; allowing command", script)
            return None
    except OSError as exc:
        logger.warning("command guard %s could not run (%s); allowing", script, exc)
        return None
    if process.returncode == REFUSED_EXIT:
        reason = stderr.decode("utf-8", errors="replace").strip()
        return reason or "Refused by the host's command guard."
    if process.returncode != 0:
        logger.warning(
            "command guard %s exited %s; allowing command: %s",
            script,
            process.returncode,
            stderr.decode("utf-8", errors="replace")[:500],
        )
    return None
