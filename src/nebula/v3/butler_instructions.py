"""Read the operator-owned Nebula-wide Butler mandate from the data directory."""

from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Butler's standing-watch rule, in both the provider and harness instructions.
# A Butler turn is over once it replies; nothing in Core runs a step that the
# reply only promises. Seen live: replies ending "Next: I'll run the review"
# that nothing ever ran.
FOLLOW_THROUGH_GUIDANCE = (
    "Your reply ends this turn, and Core runs nothing your reply only promises. "
    "Before replying, do every step of the operator's request you can do now; never "
    "end with a step you could take now (\"Next: I'll ...\") instead of taking it. "
    "When a step you commit to must wait for a goal event (a commit, a result, a "
    "report), hold it in a monitor so Core wakes this thread to take it: add the step "
    "to this thread's monitor on that goal with nebula.monitors.update, or create one "
    "with the step as its instruction and until 'done'. Then name that monitor in "
    "your reply. A step that waits on the operator is theirs: say what they must do. "
)

MONITOR_GUIDANCE = (
    "To watch a Nebula goal or project over time (for example: monitor it until it writes a report, then act), "
    "find it with nebula.monitors.targets and start a Nebula monitor with nebula.monitors.create, passing goal_id when the "
    "operator names one goal (a project_id monitor wakes on every goal in the project that no other thread monitors); "
    "Core then wakes this thread on the events chosen in wake_on (status, step, evidence, "
    "completion and more; add replies only when the condition depends on what the goal writes), "
    "across turns and restarts. "
    + FOLLOW_THROUGH_GUIDANCE
    + "Subagents have two tiers: start_subagent's tier is bulk (sweeps, command runs, log and index pulls, "
    "mechanical edits) or deep (proofs, validation, root-causing, exploit reasoning, deciding between "
    "hypotheses, reviews, anything that says prove or resolve every branch); Core picks each tier's model from "
    "Goal models. Delegate deep work on the deep tier and tell goals to do the same. When a reasoning-heavy goal "
    "would run only on a bulk model (its stage has no deep tier), tell the operator instead of pinning it there. "
    "A bulk check-in (monitor event quiet_subagent, project event chat.subagent.bulk_check_in) means a bulk "
    "subagent made many tool calls without a report; it keeps running. Have its delegating agent (the goal) ask it "
    "with message_subagent to report what it has, then start the remaining work on the deep tier; do not stop "
    "it only for the signal. "
)


MAX_INSTRUCTIONS_BYTES = 65_536
LIMIT_DETAIL = f"BUTLER.md exceeds the {MAX_INSTRUCTIONS_BYTES // 1024} KiB limit"


class ButlerInstructionsError(ValueError):
    """The configured instructions exist but cannot be used safely."""


@dataclass(frozen=True)
class ButlerInstructions:
    text: str
    sha256: str


def read_butler_instructions(data_root: Path) -> ButlerInstructions | None:
    """Read ``.butler/BUTLER.md`` without following file or directory symlinks.

    The operator creates and owns this file. A missing file disables the
    Nebula-wide scheduled mandate; Core never creates a default copy.
    """

    root_fd: int | None = None
    folder_fd: int | None = None
    file_fd: int | None = None
    try:
        root_fd = os.open(
            data_root, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
        )
        try:
            folder_fd = os.open(
                ".butler",
                os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=root_fd,
            )
        except FileNotFoundError:
            # diagnostic-expected: no project instruction directory means no override.
            return None
        try:
            file_fd = os.open(
                "BUTLER.md",
                os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=folder_fd,
            )
        except FileNotFoundError:
            # diagnostic-expected: no BUTLER.md means no project override.
            return None
        if not stat.S_ISREG(os.fstat(file_fd).st_mode):
            raise ButlerInstructionsError("BUTLER.md must be a regular file")
        content = os.read(file_fd, MAX_INSTRUCTIONS_BYTES + 1)
        if len(content) > MAX_INSTRUCTIONS_BYTES:
            raise ButlerInstructionsError(LIMIT_DETAIL)
        try:
            decoded = content.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ButlerInstructionsError("BUTLER.md must be UTF-8") from exc
        if not decoded.strip():
            raise ButlerInstructionsError("BUTLER.md is empty")
        return ButlerInstructions(
            text=decoded, sha256=hashlib.sha256(content).hexdigest()
        )
    except ButlerInstructionsError:
        raise
    except OSError as exc:
        raise ButlerInstructionsError(
            "Cannot safely read .butler/BUTLER.md in the Nebula data directory"
        ) from exc
    finally:
        for descriptor in (file_fd, folder_fd, root_fd):
            if descriptor is not None:
                os.close(descriptor)


async def butler_chat_mandate(data_root: Path | None, store: Any = None) -> str:
    """BUTLER.md for an interactive Butler chat, when the operator chose it.

    With ``NEBULA_BUTLER_CHECK_INSTRUCTIONS=butler_md`` the operator's
    BUTLER.md governs every Butler check; this gives the Butler chats the
    operator talks to (and Butler-mode threads) the same mandate. Anything
    else, or a missing or unreadable file, adds nothing.
    ``{{nebula.goal_models}}`` is filled from ``store`` (butler_goal_models.py).
    """

    import os

    if (
        data_root is None
        or os.environ.get("NEBULA_BUTLER_CHECK_INSTRUCTIONS", "").strip().casefold()
        != "butler_md"
    ):
        return ""
    try:
        loaded = read_butler_instructions(data_root)
    except ButlerInstructionsError:
        # diagnostic-expected: the scheduled check reports an invalid BUTLER.md.
        return ""
    if loaded is None:
        return ""
    from .butler_goal_models import expand_goal_models

    text = await expand_goal_models(store, loaded.text)
    return "\n\n<operator_butler_md>\n" + text + "\n</operator_butler_md>"
