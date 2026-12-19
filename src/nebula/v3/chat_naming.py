"""Shared conservative naming policy: greetings do not settle a chat's title."""

import re
from typing import Sequence, TypeVar

from .domain import ChatSession

_Message = TypeVar("_Message")

_GREETING = re.compile(
    r"\s*(?:hi|hello|hey|greetings|good (?:morning|afternoon|evening)|thanks|thank you)[!.\s]*",
    re.I,
)


def substantive_prompt(prompts: list[str]) -> str:
    return next(
        (text for text in prompts if text.strip() and not _GREETING.fullmatch(text)), ""
    )


def should_name(session: ChatSession) -> bool:
    state = session.metadata.get("initial_title_state")
    if state in {"operator", "goal"}:
        return False
    # Existing greeting titles can improve on the next substantive exchange.
    return state != "generated" or bool(_GREETING.fullmatch(session.title))


def own_messages(
    session: ChatSession, messages: Sequence[_Message]
) -> Sequence[_Message]:
    """The messages a branch added after the ones it copied from its parent.

    A branch is named from its own first exchange, not its parent's.
    """

    inherited = session.metadata.get("inherited_message_count")
    if isinstance(inherited, int) and inherited > 0:
        return messages[inherited:]
    return messages
