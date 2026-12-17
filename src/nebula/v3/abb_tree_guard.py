"""Screen agent commands with the apple_bug_bounty_program tree guard.

Nebula goal agents run shell commands through Core (``run_command``,
``ssh.<host>.run_command``, Claude's native Bash), so the guard that ABB wires
into Claude Code and Codex hooks never sees them. This calls the same script
before each command. Exit 2 refuses; the script's stderr is the reason.

A missing or broken guard allows the command and logs it: a guard defect must
not stop all research. ``NEBULA_ABB_TREE_GUARD`` overrides the script path;
an empty value turns the check off.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_GUARD = "/home/agent/apple_bug_bounty_program/tools/agent/hooks/abb_tree_guard.py"
GUARD_ENV = "NEBULA_ABB_TREE_GUARD"
PYTHON = "/usr/bin/python3"
TIMEOUT_SECONDS = 10.0
REFUSED_EXIT = 2
PUBLISH_HINT = (
    "Publish ABB files with `tools/agent/abb-publish-paths -m MSG PATH...` "
    "from /home/agent/apple_bug_bounty_program; do not retry this command."
)


def guard_path() -> Path | None:
    value = os.environ.get(GUARD_ENV, DEFAULT_GUARD).strip()
    return Path(value) if value else None


async def abb_tree_refusal(
    command: str, cwd: str | os.PathLike[str] | None
) -> str | None:
    """Return the refusal reason, or None when the command may run."""

    script = guard_path()
    if script is None or not command.strip():
        return None
    if not script.is_file():
        logger.debug("abb tree guard %s is missing; allowing", script)
        return None
    payload = json.dumps({"tool_input": {"command": command, "cwd": str(cwd or "/")}})
    try:
        process = await asyncio.create_subprocess_exec(
            PYTHON,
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
            logger.warning("abb tree guard timed out; allowing command")
            return None
    except OSError as exc:
        logger.warning("abb tree guard could not run (%s); allowing command", exc)
        return None
    if process.returncode == REFUSED_EXIT:
        reason = stderr.decode("utf-8", errors="replace").strip()
        reason = reason or "abb_tree_guard: blocked"
        if "abb-publish-paths" not in reason:
            reason = f"{reason}\n{PUBLISH_HINT}"
        return reason
    if process.returncode != 0:
        logger.warning(
            "abb tree guard failed with exit %s; allowing command: %s",
            process.returncode,
            stderr.decode("utf-8", errors="replace")[:500],
        )
    return None
