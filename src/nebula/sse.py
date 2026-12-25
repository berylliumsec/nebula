"""One server-sent-event decoder for every client Nebula runs.

It is independent of Core, httpx and terminal imports, so the paired terminal
client can share it.
"""

from __future__ import annotations

import re
from typing import NamedTuple

_LINE_END = re.compile(r"\r\n|\r|\n")


class SseEvent(NamedTuple):
    name: str
    data: tuple[str, ...]


class SseDecoder:
    """Turn decoded stream text, in chunks of any size, into events.

    SSE lines end only at LF, CRLF or CR. ``str.splitlines()``, and so httpx's
    ``iter_lines()``, also break at U+2028, U+2029 and U+0085, which a server
    serialising with ``ensure_ascii=False`` sends raw inside JSON strings; one
    event would then arrive as unparsable halves. Comments and fields other
    than ``event`` and ``data`` are skipped, as are events without data.
    """

    def __init__(self) -> None:
        self._buffer = ""
        self._scanned = 0
        self._name = ""
        self._data: list[str] = []
        self._data_size = 0

    @property
    def pending(self) -> int:
        """Characters held for the event that has not ended yet."""

        return len(self._buffer) + self._data_size

    def feed(self, text: str) -> list[SseEvent]:
        self._buffer += text
        events: list[SseEvent] = []
        start = 0
        while True:
            match = _LINE_END.search(self._buffer, max(start, self._scanned))
            if match is None:
                self._scanned = len(self._buffer)
                break
            if match.group() == "\r" and match.end() == len(self._buffer):
                # A trailing CR may be the first half of a CRLF; wait for more.
                self._scanned = match.start()
                break
            self._take(self._buffer[start : match.start()], events)
            start = match.end()
        self._buffer = self._buffer[start:]
        self._scanned = max(0, self._scanned - start)
        return events

    def finish(self) -> list[SseEvent]:
        """Return an event the server ended by closing instead of a blank line."""

        events: list[SseEvent] = []
        tail, self._buffer, self._scanned = self._buffer.rstrip("\r"), "", 0
        if tail:
            self._take(tail, events)
        self._take("", events)
        return events

    def _take(self, line: str, events: list[SseEvent]) -> None:
        if not line:
            if self._data:
                events.append(SseEvent(self._name, tuple(self._data)))
            self._name, self._data, self._data_size = "", [], 0
        elif line.startswith("data:"):
            value = line[5:].removeprefix(" ")
            self._data.append(value)
            self._data_size += len(value)
        elif line.startswith("event:"):
            self._name = line[6:].strip()
