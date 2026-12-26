"""Thread/context seam for local or remote synchronous index implementations."""

import asyncio
import hashlib
import json

from .async_utils import finish_cleanup

# About what the local embedding model reads (256 tokens) of dense text.
QUESTION_END_CHARACTERS = 500


def index_digest(chunks) -> str:
    return hashlib.sha256(
        json.dumps(
            chunks,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    ).hexdigest()


def question_ends(text: str, limit: int) -> list[str]:
    """``text``, or its two ends when it is longer than ``limit`` characters.

    An operator's question sits before or after a long paste, and an embedding
    model reads only the first few hundred characters it is given. Each end is
    therefore a search of its own, short enough to be read whole, and is cut
    between words where it can be. The middle of the paste is not searched.
    """

    text = text.strip()
    if len(text) <= limit:
        return [text] if text else []
    first, last = text[:QUESTION_END_CHARACTERS], text[-QUESTION_END_CHARACTERS:]
    head = first.rsplit(None, 1)
    tail = last.split(None, 1)
    return list(
        dict.fromkeys(
            (
                (head[0] if len(head) == 2 else first).strip(),
                (tail[1] if len(tail) == 2 else last).strip(),
            )
        )
    )


async def index_call(callback, /, *args, **kwargs):
    # Context, including the exact project fence, crosses the thread boundary.
    # Accepted index work finishes before a cancelled owner can retire.
    return await finish_cleanup(asyncio.to_thread(callback, *args, **kwargs))
