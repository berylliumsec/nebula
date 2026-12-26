"""Tool calls a model wrote into its reply in its own native markup.

A serving runtime that does not run a model's tool parser leaves the call in
the Chat Completions ``content`` field. vLLM and SGLang skip the parser for
a request that declares no tools or sets ``tool_choice: "none"``, and some
OpenRouter upstreams never run it. Four grammars arrive this way:

- DeepSeek's DSML, read by :mod:`nebula.v3.dsml`;
- GLM 4.5 and later::

      <tool_call>name<arg_key>key</arg_key><arg_value>value</arg_value></tool_call>

  GLM-4.5's template puts a newline after the name and after each element,
  and the 4.7 and 5.x templates put none;
- Qwen 2.5 and 3, and the Hermes templates they follow (vLLM's ``hermes``
  tool parser reads the same shape)::

      <tool_call>
      {"name": "name", "arguments": {"key": "value"}}
      </tool_call>
- DeepSeek V3 and R1 special tokens::

      <｜tool▁calls▁begin｜><｜tool▁call▁begin｜>function<｜tool▁sep｜>name
      ```json
      {"key": "value"}
      ```<｜tool▁call▁end｜><｜tool▁calls▁end｜>

  and V3.1's ``<｜tool▁call▁begin｜>name<｜tool▁sep｜>{...}<｜tool▁call▁end｜>``.

Some models also write calls in XML shapes no template defines. Core reads
three of them, and only against the tools the request offered (Nebula names
and the wire names a vendor saw), with each value parsed by the tool's input
schema:

- a named call in the ``<tool_call>`` tag::

      <tool_call>
      <tool_name>name</tool_name>
      <parameter name="key">value</parameter>
      </tool_call>

- bare parameters, one of which names the tool, sometimes followed by a
  stray ``</parameter>``::

      <parameter name="tool_name">name</parameter>
      <parameter name="key">value</parameter>

- an element named after the tool, with one child element per argument::

      <name>
      <key>value</key>
      </name>

A string value is kept exactly as written; an integer, number, boolean,
array or object only where the schema declares that type. A parameter the
schema does not declare makes the call unreadable unless the schema allows
additional properties. Prose may mention these tags, so a frame counts only
outside a fenced code block (for bare parameters and elements also outside
``~~~`` blocks, inline code, ``<pre>``, ``<code>`` and HTML comments), when it
names an offered tool and, for bare parameters and elements, carries at least
one argument the tool's schema declares. Such a frame whose arguments do not fit the schema becomes a call
with ``invalid_reason`` and no arguments: it never runs, and the model is told
why and re-issues it. Without the request's tools, :func:`frame_start` still
finds the first two shapes, so a frame Core could not read is quarantined;
an element named after a tool cannot be told from prose without them.

Each is a control frame, never an answer. A frame Core can read completely
becomes an ordinary tool call, which goes to the same broker, policy and
approval path as any other: nothing here executes or allows anything.
Parsing is all-or-nothing per frame, and a frame Core cannot read stays in
the text for the caller's quarantine, which :func:`frame_start` finds
wherever it begins.

GLM's and Qwen's tag is plain enough for an answer to mention, so a frame
starts only where the tag is followed by a tool name and then a line break,
an argument or the close, where argument tags follow it before it closes, or
where it opens a JSON object whose first key is ``name`` or ``arguments``.
DSML tags and DeepSeek's special tokens are never prose.
"""

from __future__ import annotations

import json
import re
from bisect import bisect_right
from dataclasses import dataclass, field
from typing import Any, Callable, Literal, Mapping

from . import dsml

Markup = Literal["dsml", "glm", "deepseek", "hermes", "named", "parameters", "element"]

# The input schema of each tool a request offered, under every name the model
# may write for it (Nebula's and the wire name a vendor saw).
ToolSchemas = Mapping[str, Mapping[str, Any]]

_TOOL_NAME = re.compile(r"^[a-z][a-z0-9_.-]{1,127}$")

_GLM_OPEN = "<tool_call>"
_GLM_FRAME = re.compile(r"<tool_call>(?P<body>.*?)</tool_call>", re.DOTALL)
_GLM_CLOSE = "</tool_call>"
_GLM_ARGUMENT_TAGS = ("<arg_key>", "<arg_value>")
# Where a frame starts: the tag and a name, then the line break GLM-4.5
# writes after it, an argument or the close.
_GLM_START = re.compile(
    r"<tool_call>\s*[A-Za-z_][\w.-]*(?:[ \t]*\n|\s*(?:<arg_key>|</tool_call>))"
)
# A tail that is still on its way to such a start.
_GLM_PENDING = re.compile(r"<tool_call>\s*(?:[A-Za-z_][\w.-]*\s*)?(?P<rest><[^>]*)?")
_GLM_PENDING_ELEMENTS = ("<arg_key>", "<tool_name>", _GLM_CLOSE)
_GLM_NAME = re.compile(r"\s*(?P<name>[^\s<]+)\s*")
_GLM_ARGUMENT = re.compile(
    r"<arg_key>(?P<key>.*?)</arg_key>\s*<arg_value>(?P<value>.*?)</arg_value>\s*",
    re.DOTALL,
)
# A pending GLM start is only ever this long: a name is at most 128
# characters. A longer tail is released rather than held indefinitely.
_GLM_PENDING_WINDOW = 256

# Qwen and Hermes put one JSON object in the same tag. A frame starts where
# the tag opens an object whose first key is one a call has.
_HERMES_KEYS = ("name", "arguments")
_HERMES_START = re.compile(r'<tool_call>\s*\{\s*"(?:name|arguments)"\s*:')
# A tail that is still on its way to such a start.
_HERMES_PENDING = re.compile(
    r'<tool_call>\s*(?:\{\s*(?:"(?P<key>[a-z]*)(?P<closed>")?\s*)?)?'
)

# The tool a ``<tool_call>`` body names, also where the rest is unreadable.
_TOOL_CALL_NAME = re.compile(
    r'\s*(?:\{\s*"name"\s*:\s*"(?P<json>[^"]*)"|(?P<glm>[A-Za-z_][\w.-]*))'
)

# A ``<tool_call>`` tag that names its tool in a ``<tool_name>`` element.
_NAMED_START = re.compile(r"<tool_call>\s*<tool_name>")
_NAMED_HEAD = re.compile(r"\s*<tool_name>\s*(?P<name>[^<]*?)\s*</tool_name>\s*")
_XML_PARAMETER = re.compile(
    r'<parameter\s+name\s*=\s*"(?P<key>[^"<>]*)"\s*>(?P<value>.*?)</parameter>\s*',
    re.DOTALL,
)
# The opening tag of a parameter, wherever it is.
_PARAMETER_TAG = re.compile(r'<parameter\s+name\s*=\s*"(?P<key>[A-Za-z_][\w.-]*)"\s*>')
# A run of complete parameters, and the stray close some replies end with.
_PARAMETER_RUN = re.compile(
    r'(?:<parameter\s+name\s*=\s*"[^"<>]*"\s*>.*?</parameter>\s*)+(?:</parameter>)?',
    re.DOTALL,
)
_PARAMETER_TOOL_NAME = "tool_name"
_PARAMETER_OPENING = '<parameter name="'
_PARAMETER_NAMING = f'<parameter name="{_PARAMETER_TOOL_NAME}">'
_PARAMETER_PENDING = re.compile(r'<parameter\s+name\s*=\s*"[A-Za-z0-9_.-]{0,128}"?\s*')
_ELEMENT_CHILD = re.compile(
    r"<(?P<key>[A-Za-z_][\w.-]*)>(?P<value>.*?)</(?P=key)>\s*", re.DOTALL
)
# What may stand before a fence on its line: indentation, quote and list marks.
_FENCE_LEAD = re.compile(r"[ \t]*(?:(?:>|[-*+]|\d{1,9}[.)])[ \t]*)*")
_FENCE_RUN = re.compile(r"`{3,}")
_AFTER_TAG = re.compile(r"[\w\"/]>")
# A language and nothing else, as in ``Example: ```xml``.
_FENCE_LANGUAGE = re.compile(r"[\w+-]+[ \t\r]*(?:\n|\Z)")
# Words after a fence that are a sentence, not the options of a new block.
_FENCE_PROSE = re.compile(
    r"[ \t]+(?!\{)[^\s=]+(?:[ \t]+[^\s={}]+)*[ \t]*[.:!?\u2026][ \t\r]*"
    r"|[ \t]+[A-Z][\w']*(?:[ \t]+[^\s={}]+)+[ \t\r]*"
)
# What opens or closes a quotation other than a backtick block, and the blank
# lines that end a paragraph.
_QUOTE_TOKEN = re.compile(
    rf"^{_FENCE_LEAD.pattern}(?P<tilde>~{{3,}})(?P<info>[^\n]*)"
    r"|(?P<ticks>`+)"
    r"|(?P<comment><!--)|(?P<uncomment>-->)"
    r"|<(?P<close>/?)(?P<tag>pre|code)(?:\s[^<>\n]{0,200})?>"
    r"|(?P<blank>^[ \t\r]*\n)",
    re.MULTILINE | re.IGNORECASE,
)
_LINE_END = re.compile(r"[ \t\r]*(?:\n|\Z)")
_INTEGER = re.compile(r"^-?\d+$")
_NUMBER = re.compile(r"^-?(0|[1-9]\d*)(\.\d+)?([eE][-+]?\d+)?$")

# DeepSeek writes U+FF5C pipes and U+2581 word separators; routes that
# normalize text turn the pipes into ASCII, which is read the same way.
_DS_PIPE = "[|\uff5c]"


def _deepseek_token(name: str) -> str:
    return rf"<{_DS_PIPE}tool\u2581{name}{_DS_PIPE}>"


_DS_FRAME = re.compile(
    _deepseek_token("calls\u2581begin")
    + r"(?P<body>.*?)"
    + _deepseek_token("calls\u2581end"),
    re.DOTALL,
)
_DS_CALL = re.compile(
    r"\s*"
    + _deepseek_token("call\u2581begin")
    + r"(?P<call>.*?)"
    + _deepseek_token("call\u2581end")
    + r"\s*",
    re.DOTALL,
)
_DS_SEPARATOR = re.compile(_deepseek_token("sep"))
# Any of the protocol's tool tokens, complete or not.
_DS_START = re.compile(rf"<{_DS_PIPE}tool\u2581")
_DS_OPENING = "<|tool\u2581"
_DS_FENCE = "```"


@dataclass(frozen=True)
class MarkupCall:
    """One recovered call and the markup it arrived in."""

    name: str
    arguments: dict[str, Any]
    markup: Markup
    # Why a call that named an offered tool could not be read: its arguments
    # are then empty, it never runs, and the model is told the reason.
    invalid_reason: str | None = None


@dataclass(frozen=True)
class MarkupRecovery:
    """What a scan of one assistant message found.

    ``text`` is the message with every frame Core could read removed, and
    every frame it could not read still in place.
    """

    calls: list[MarkupCall] = field(default_factory=list)
    text: str = ""
    unparsed_frames: int = 0

    @property
    def recovered(self) -> bool:
        return bool(self.calls)


def _unfenced_start(
    pattern: re.Pattern[str], text: str, streaming: bool, code: CodeSpans
) -> int | None:
    """Where ``pattern`` first matches outside a fenced code block."""

    if _GLM_OPEN not in text:
        return None
    for match in pattern.finditer(text):
        if not code.example(match.start(), streaming):
            return match.start()
    return None


def _glm_start(text: str, streaming: bool, code: CodeSpans) -> int | None:
    if _GLM_OPEN not in text:
        return None
    first = _unfenced_start(_GLM_START, text, streaming, code)
    # A tag whose arguments follow before it closes is a frame too, even
    # when what sits between them is not a name Core could read.
    start = text.find(_GLM_OPEN)
    while start >= 0 and (first is None or start < first):
        close = text.find(_GLM_CLOSE, start)
        frame = text[start : close if close >= 0 else len(text)]
        if any(tag in frame for tag in _GLM_ARGUMENT_TAGS) and not code.example(
            start, streaming
        ):
            return start
        start = text.find(_GLM_OPEN, start + 1)
    return first


class CodeSpans:
    """Where code is in one text: fenced blocks and one-line code spans.

    ``strict`` holds the closed blocks a Markdown renderer sees. A model's
    fences can be read in two ways; what either calls an example must not run.
    ``quoted`` holds what is shown as text in any other way.
    """

    def __init__(
        self,
        spans: list[tuple[int, int]],
        open_from: int | None,
        *,
        strict: list[tuple[int, int]] | None = None,
        quoted: list[tuple[int, int]] | None = None,
    ) -> None:
        self._starts = [start for start, _ in spans]
        self._ends = [end for _, end in spans]
        self._open_from = open_from
        self._strict = strict or []
        self._quoted = quoted or []

    def inside(self, index: int) -> bool:
        if self.closed_around(index) or (
            self._open_from is not None and self._open_from <= index
        ):
            return True
        return _within(self._strict, index)

    def shown(self, index: int) -> bool:
        """Whether ``index`` is inside code or quoted in another way."""

        return self.inside(index) or _within(self._quoted, index)

    def closed_around(self, index: int) -> bool:
        """Whether ``index`` is inside code that also ends."""

        before = bisect_right(self._starts, index) - 1
        return before >= 0 and index < self._ends[before]

    def example(self, index: int, streaming: bool) -> bool:
        """Whether a tag at ``index`` is shown in code rather than meant.

        A block that never closes is a call the model was cut off in, which
        only a finished reply can tell.
        """

        return self.inside(index) if streaming else self.closed_around(index)


def _within(spans: list[tuple[int, int]], index: int) -> bool:
    before = bisect_right(spans, (index, index)) - 1
    # A span that starts here is sorted after ``(index, index)``.
    if before + 1 < len(spans) and spans[before + 1][0] == index:
        before += 1
    return before >= 0 and spans[before][0] <= index < spans[before][1]


class CodeFences:
    """The code blocks still open after the lines read so far.

    Three backticks that neither start a line nor pair up on theirs are prose
    or part of an argument. With only a language after them they may open a
    block (``Example: ```xml``). It stays tentative until it closes: a block
    that starts a line shows that those backticks were prose.
    """

    def __init__(self) -> None:
        # The length of each open fence, outermost first: a Markdown example
        # can hold blocks whose fences are as long as its own.
        self._open: list[int] = []
        self._tentative = False
        # What else is open: "~", "`" (with its length), "pre", "code", "<!--".
        self._quote = ""
        self._quote_length = 0

    def copy(self) -> CodeFences:
        copied = CodeFences()
        copied._open = list(self._open)
        copied._tentative = self._tentative
        copied._quote, copied._quote_length = self._quote, self._quote_length
        return copied

    def read(
        self, text: str, *, streaming: bool = False, quotes: bool = True
    ) -> CodeSpans:
        """Read ``text``, which starts a line, and say where its code is.

        What could be an example counts as one. A missed call stays in the
        answer, where the operator sees that it did not run; a false one runs
        a command nobody asked for.
        """

        spans: list[tuple[int, int]] = []
        # One-line code spans that count only if the tentative block does not.
        held: list[tuple[int, int]] = []
        opened = 0
        position = 0
        while (found := _FENCE_RUN.search(text, position)) is not None:
            line_start = text.rfind("\n", 0, found.start()) + 1
            line_end = text.find("\n", found.end())
            if line_end < 0:
                line_end = len(text)
            position = line_end
            runs = [
                run.span() for run in _FENCE_RUN.finditer(text, line_start, line_end)
            ]
            index = 0
            while index < len(runs):
                start, end = runs[index]
                length = end - start
                pair = next(
                    (
                        later
                        for later in range(index + 1, len(runs))
                        if runs[later][1] - runs[later][0] >= length
                    ),
                    None,
                )
                if pair is not None:
                    if not self._open:
                        spans.append((start, runs[pair][1]))
                    elif self._tentative:
                        held.append((start, runs[pair][1]))
                    index = pair + 1
                    continue
                leads = (
                    index == 0
                    and _FENCE_LEAD.fullmatch(text, line_start, start) is not None
                )
                language = _FENCE_LANGUAGE.match(text, end) is not None
                index += 1
                if not self._open:
                    if leads or language:
                        self._open = [length]
                        self._tentative = not leads
                        opened = start
                elif length < self._open[-1]:
                    continue
                elif leads and (language or self._opens(text, end, line_end)):
                    if self._tentative:
                        # The earlier backticks were prose, or a block whose
                        # end had words after it: what follows them may be an
                        # example.
                        spans.append((opened, start))
                        held = []
                        self._open = []
                        self._tentative = False
                        opened = start
                    self._open.append(length)
                elif (
                    leads
                    or not text[end:line_end].strip()
                    or _AFTER_TAG.fullmatch(text, max(0, start - 2), start)
                ):
                    self._open.pop()
                    if not self._open:
                        spans.append((opened, end))
                        held = []
                        self._tentative = False
        if self._tentative:
            spans.extend(held)
        open_from = opened if self._open else None
        return CodeSpans(
            spans,
            open_from,
            strict=None if streaming else _rendered_blocks(text),
            quoted=self._quotes(text, CodeSpans(spans, open_from)) if quotes else None,
        )

    def _quotes(self, text: str, code: CodeSpans) -> list[tuple[int, int]]:
        """What ``text`` shows as text outside backtick blocks.

        Only what comes before a place decides about it, so an answer reads
        the same while it streams: an inline code span that never closes
        lasts until its paragraph ends.
        """

        quoted: list[tuple[int, int]] = []
        opened = 0
        for token in _QUOTE_TOKEN.finditer(text):
            start = token.start("tilde") if token["tilde"] else token.start()
            if code.inside(start):
                # A block ends the paragraph before it.
                closes = self._quote in {"`", "code"}
            elif self._quote == "~":
                closes = (
                    token["tilde"] is not None
                    and len(token["tilde"]) >= self._quote_length
                    and not token["info"].strip()
                )
            elif self._quote == "<!--":
                closes = token["uncomment"] is not None
            elif self._quote == "pre":
                closes = bool(token["close"]) and token["tag"].lower() == "pre"
            elif self._quote:
                closes = (
                    token["blank"] is not None
                    or token["tilde"] is not None
                    or (
                        len(token["ticks"] or "") == self._quote_length
                        if self._quote == "`"
                        else bool(token["close"]) and token["tag"].lower() == "code"
                    )
                )
            else:
                closes = False
            if closes:
                quoted.append((opened, start))
                closed, self._quote = self._quote, ""
                # A ``~~~`` line ends a paragraph and opens a block of its own.
                if token["tilde"] is None or closed == "~":
                    continue
            if self._quote or code.inside(start):
                continue
            if token["tilde"]:
                self._quote, self._quote_length = "~", len(token["tilde"])
            elif token["ticks"]:
                length = len(token["ticks"])
                if text[start - 1 : start] == "\\":
                    length -= 1
                # Three or more open a span only as in "Write: ```".
                if length in {1, 2} or (length and _LINE_END.match(text, token.end())):
                    self._quote, self._quote_length = "`", length
            elif token["comment"]:
                self._quote = "<!--"
            elif token["tag"] and not token["close"]:
                self._quote = token["tag"].lower()
            opened = token.end()
        if self._quote:
            quoted.append((opened, len(text) + 1))
        return quoted

    @staticmethod
    def _opens(text: str, end: int, line_end: int) -> bool:
        """Whether what follows a fence describes a block (``xml title="x"``)."""

        rest = text[end:line_end]
        return (
            any(character.isalnum() for character in rest)
            and not rest.startswith("<")
            and _FENCE_PROSE.fullmatch(rest) is None
        )


def _rendered_blocks(text: str) -> list[tuple[int, int]]:
    """The closed blocks of ``text`` as Markdown defines them.

    Only a bare fence closes a block there, and blocks do not nest.
    """

    blocks: list[tuple[int, int]] = []
    opened: tuple[int, int] | None = None
    position = 0
    while (run := _FENCE_RUN.search(text, position)) is not None:
        line_start = text.rfind("\n", 0, run.start()) + 1
        line_end = text.find("\n", run.end())
        if line_end < 0:
            line_end = len(text)
        position = line_end
        if _FENCE_LEAD.fullmatch(text, line_start, run.start()) is None:
            continue
        rest = text[run.end() : line_end]
        length = run.end() - run.start()
        if opened is None:
            if "`" not in rest:
                opened = (run.start(), length)
        elif length >= opened[1] and not rest.strip():
            blocks.append((opened[0], run.end()))
            opened = None
    return blocks


def _line_start(text: str, index: int) -> bool:
    return not text[text.rfind("\n", 0, index) + 1 : index].strip()


def _named_start(text: str, streaming: bool, code: CodeSpans) -> int | None:
    return _unfenced_start(_NAMED_START, text, streaming, code)


def _parameter_start(text: str, code: CodeSpans) -> int | None:
    """Where bare parameters start: one naming the tool, or one opening a line."""

    if "<parameter" not in text:
        return None
    for match in _PARAMETER_TAG.finditer(text):
        start = match.start()
        if code.shown(start):
            continue
        if match.group("key") == _PARAMETER_TOOL_NAME or _line_start(text, start):
            return start
    return None


def _hermes_start(text: str, streaming: bool, code: CodeSpans) -> int | None:
    return _unfenced_start(_HERMES_START, text, streaming, code)


def _deepseek_start(text: str) -> int | None:
    if "tool\u2581" not in text:
        return None
    match = _DS_START.search(text)
    return match.start() if match is not None else None


def frame_start(
    text: str, *, streaming: bool = False, fences: CodeFences | None = None
) -> int | None:
    """Where the first native tool frame in ``text`` begins, or ``None``.

    A caller asks after :func:`recover` has taken every frame it could read,
    so a frame still in the text is one Core could not read, and nothing
    from there on is an answer. ``streaming`` says that more text may follow,
    and ``fences`` holds the code blocks open in the lines before ``text``.
    """

    code = CodeSpans([], None)
    if _GLM_OPEN in text or "<parameter" in text:
        code = (fences.copy() if fences is not None else CodeFences()).read(
            text, streaming=streaming
        )
    starts = [
        start
        for start in (
            dsml.frame_start(text),
            _glm_start(text, streaming, code),
            _named_start(text, streaming, code),
            _hermes_start(text, streaming, code),
            _deepseek_start(text),
            _parameter_start(text, code),
        )
        if start is not None
    ]
    return min(starts, default=None)


def is_frame(text: str) -> bool:
    """Whether ``text`` is a native tool frame with no answer before it."""

    return frame_start(text.strip()) == 0


def _glm_pending(tail: str) -> bool:
    if _GLM_OPEN.startswith(tail):
        return True
    match = _GLM_PENDING.fullmatch(tail)
    if match is None:
        return False
    rest = match.group("rest") or ""
    return not rest or any(
        element.startswith(rest) for element in _GLM_PENDING_ELEMENTS
    )


def _hermes_pending(tail: str) -> bool:
    match = _HERMES_PENDING.fullmatch(tail)
    if match is None:
        return False
    key = match.group("key")
    if key is None:
        return True
    if match.group("closed"):
        return key in _HERMES_KEYS
    return any(name.startswith(key) for name in _HERMES_KEYS)


def _tool_call_partial_start(text: str) -> int:
    window = max(0, len(text) - _GLM_PENDING_WINDOW)
    start = text.find("<", window)
    while start >= 0:
        tail = text[start:]
        if _glm_pending(tail) or _hermes_pending(tail):
            return start
        start = text.find("<", start + 1)
    return len(text)


def _parameter_pending(text: str, start: int) -> bool:
    tail = text[start:]
    if _PARAMETER_NAMING.startswith(tail):
        return True
    return _line_start(text, start) and (
        _PARAMETER_OPENING.startswith(tail)
        or _PARAMETER_PENDING.fullmatch(tail) is not None
    )


def _parameter_partial_start(text: str) -> int:
    window = max(0, len(text) - _GLM_PENDING_WINDOW)
    start = text.find("<", window)
    while start >= 0:
        if _parameter_pending(text, start):
            return start
        start = text.find("<", start + 1)
    return len(text)


def _deepseek_partial_start(text: str) -> int:
    for start in range(max(0, len(text) - len(_DS_OPENING) + 1), len(text)):
        if _DS_OPENING.startswith(text[start:].replace("\uff5c", "|")):
            return start
    return len(text)


def partial_tag_start(text: str) -> int:
    """Where a tail of ``text`` that could still start a frame begins.

    A streamed answer can show everything before this index and hold the rest
    until the next piece settles it. Without such a tail this is ``len(text)``.
    """

    return min(
        dsml.partial_tag_start(text),
        _tool_call_partial_start(text),
        _deepseek_partial_start(text),
        _parameter_partial_start(text),
    )


def _arguments_object(source: str) -> dict[str, Any] | None:
    try:
        value = json.loads(source)
    except ValueError:  # diagnostic-expected: frame left in the text for quarantine
        return None
    return value if isinstance(value, dict) else None


def _parse_glm(body: str) -> list[MarkupCall] | None:
    head = _GLM_NAME.match(body)
    if head is None or not _TOOL_NAME.match(head.group("name")):
        return None
    arguments: dict[str, Any] = {}
    cursor = head.end()
    while cursor < len(body):
        argument = _GLM_ARGUMENT.match(body, cursor)
        # Anything but arguments after the name is an instruction Core does
        # not understand, so the call is read whole or not at all.
        if argument is None:
            return None
        key = argument.group("key").strip()
        # A repeated key is ambiguous about which value wins, and an empty
        # one has no argument to fill.
        if not key or key in arguments:
            return None
        arguments[key] = dsml.decode_value(argument.group("value"))
        cursor = argument.end()
    return [MarkupCall(name=head.group("name"), arguments=arguments, markup="glm")]


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [key for key, _value in pairs]
    if len(set(keys)) != len(keys):
        # A repeated key is ambiguous about which value wins.
        raise ValueError("repeated key")
    return dict(pairs)


def _json_object(source: str) -> dict[str, Any] | None:
    try:
        value = json.loads(source, object_pairs_hook=_unique_object)
    except ValueError:  # diagnostic-expected: frame left in the text for quarantine
        return None
    return value if isinstance(value, dict) else None


def _parse_hermes(body: str) -> list[MarkupCall] | None:
    call = _json_object(body.strip())
    # Any other key is an instruction Core does not understand, so the call
    # is read whole or not at all.
    if call is None or sorted(call) != sorted(_HERMES_KEYS):
        return None
    name, arguments = call["name"], call["arguments"]
    if not isinstance(name, str) or not _TOOL_NAME.match(name):
        return None
    # A template that renders history arguments as a JSON string teaches the
    # model to write them that way.
    if isinstance(arguments, str):
        arguments = _json_object(arguments)
    if not isinstance(arguments, dict):
        return None
    return [MarkupCall(name=name, arguments=arguments, markup="hermes")]


_UNREADABLE_VALUE = object()


def _schema_types(schema: Mapping[str, Any]) -> list[str]:
    declared = schema.get("type")
    if isinstance(declared, str):
        return [declared]
    if isinstance(declared, list):
        return [item for item in declared if isinstance(item, str)]
    return []


def _schema_value(raw: str, schema: Any) -> Any:
    """``raw`` as the schema declares it, or ``_UNREADABLE_VALUE``.

    Text is a string unless the schema declares another type and not string,
    so a value is never guessed into a number or a structure.
    """

    types = _schema_types(schema) if isinstance(schema, Mapping) else []
    if not types or "string" in types:
        return raw
    value = raw.strip()
    for kind in types:
        if kind == "null" and value == "null":
            return None
        if kind == "boolean" and value in {"true", "false"}:
            return value == "true"
        if kind == "integer" and _INTEGER.match(value):
            return int(value)
        if kind == "number" and _NUMBER.match(value):
            return json.loads(value)
        if kind in {"array", "object"}:
            try:
                decoded = json.loads(value)
            except (
                ValueError
            ):  # diagnostic-expected: the call is refused with the reason
                continue
            if isinstance(decoded, list if kind == "array" else dict):
                return decoded
    return _UNREADABLE_VALUE


def _schema_properties(schema: Mapping[str, Any]) -> Mapping[str, Any]:
    properties = schema.get("properties")
    return properties if isinstance(properties, Mapping) else {}


def _declares_any(schema: Mapping[str, Any], pairs: list[tuple[str, str]]) -> bool:
    properties = _schema_properties(schema)
    return any(key in properties for key, _value in pairs)


def _schema_call(
    name: str,
    pairs: list[tuple[str, str]],
    schema: Mapping[str, Any],
    markup: Markup,
) -> MarkupCall:
    """A call to ``name`` with ``pairs`` read by the tool's input schema.

    Arguments that do not fit make a call that never runs: the model named a
    tool it was offered, so it is told why rather than left without an answer.
    """

    properties = _schema_properties(schema)
    additional = schema.get("additionalProperties", False)
    arguments: dict[str, Any] = {}
    reasons: list[str] = []
    for key, raw in pairs:
        if not key:
            reasons.append("a parameter had no name")
            continue
        if key in arguments:
            reasons.append(f"parameter {key[:64]!r} was given twice")
            continue
        if key in properties:
            declared = properties[key]
        elif additional is True or isinstance(additional, Mapping):
            declared = additional if isinstance(additional, Mapping) else {}
        else:
            reasons.append(f"{key[:64]!r} is not a parameter of this tool")
            continue
        value = _schema_value(raw, declared)
        if value is _UNREADABLE_VALUE:
            kinds = "/".join(_schema_types(declared))
            reasons.append(f"parameter {key[:64]!r} is not a valid {kinds}")
            continue
        arguments[key] = value
    required = schema.get("required")
    if isinstance(required, list):
        missing = [
            key for key in required if isinstance(key, str) and key not in arguments
        ]
        if missing and not reasons:
            reasons.append(
                "missing required parameter"
                + ("s " if len(missing) > 1 else " ")
                + ", ".join(repr(key[:64]) for key in missing[:8])
            )
    if reasons:
        return MarkupCall(
            name=name,
            arguments={},
            markup=markup,
            invalid_reason=(
                "the call was written as text markup and could not be read: "
                + "; ".join(reasons[:8])
            ),
        )
    return MarkupCall(name=name, arguments=arguments, markup=markup)


def _parse_named(body: str, tools: ToolSchemas) -> list[MarkupCall] | None:
    """``<tool_name>`` and then ``<parameter>`` elements, for an offered tool."""

    head = _NAMED_HEAD.match(body)
    if head is None or head.group("name") not in tools:
        return None
    name = head.group("name")
    pairs: list[tuple[str, str]] = []
    cursor = head.end()
    while cursor < len(body):
        parameter = _XML_PARAMETER.match(body, cursor)
        if parameter is None:
            # The tag names an offered tool, so this is a call; what follows
            # the name is just not one Core can read.
            return [
                MarkupCall(
                    name=name,
                    arguments={},
                    markup="named",
                    invalid_reason=(
                        "the call was written as text markup and held something "
                        "other than <parameter> elements"
                    ),
                )
            ]
        pairs.append((parameter.group("key").strip(), parameter.group("value")))
        cursor = parameter.end()
    return [_schema_call(name, pairs, tools[name], "named")]


def _parse_tool_call(
    frame: re.Match[str], fenced: bool, tools: ToolSchemas | None
) -> list[MarkupCall] | None:
    """GLM names the tool first; Qwen and Hermes write one JSON object.

    In a fenced code block only a call to an offered tool is read. Any other
    is an example in an answer about tool calling: ``[]``.
    """

    body = frame.group("body")
    if body.lstrip().startswith("{"):
        calls = _parse_hermes(body)
    elif tools and body.lstrip().startswith("<tool_name>"):
        calls = _parse_named(body, tools)
    else:
        calls = _parse_glm(body)
    if fenced and not (calls and all(call.name in (tools or {}) for call in calls)):
        named = _TOOL_CALL_NAME.match(body)
        name = (named.group("json") or named.group("glm")) if named else None
        if calls or name not in (tools or {}):
            return []
        # A call to an offered tool that Core cannot read. Left in the text it
        # would pass for an example, and the model would never hear of it.
        return [
            MarkupCall(
                name=str(name),
                arguments={},
                markup="hermes" if named and named.group("json") else "glm",
                invalid_reason=(
                    "the call was written as text markup that could not be read"
                ),
            )
        ]
    return calls


def _parse_parameters(
    frame: re.Match[str], fenced: bool, tools: ToolSchemas
) -> list[MarkupCall]:
    """Bare parameters, one of which names an offered tool; ``[]`` when not."""

    if fenced:
        return []
    pairs = [
        (parameter.group("key").strip(), parameter.group("value"))
        for parameter in _XML_PARAMETER.finditer(frame.group(0))
    ]
    names = [value for key, value in pairs if key == _PARAMETER_TOOL_NAME]
    if len(names) != 1:
        return []
    name = names[0].strip()
    schema = tools.get(name)
    arguments = [(key, value) for key, value in pairs if key != _PARAMETER_TOOL_NAME]
    if schema is None or not _declares_any(schema, arguments):
        return []
    return [_schema_call(name, arguments, schema, "parameters")]


def _parse_element(
    frame: re.Match[str], fenced: bool, tools: ToolSchemas
) -> list[MarkupCall]:
    """An offered tool's element holding argument elements; ``[]`` when not."""

    if fenced:
        return []
    name = frame.group("name")
    body = frame.group("body")
    pairs: list[tuple[str, str]] = []
    cursor = len(body) - len(body.lstrip())
    while cursor < len(body):
        child = _ELEMENT_CHILD.match(body, cursor)
        if child is None:
            return []
        pairs.append((child.group("key"), child.group("value")))
        cursor = child.end()
    if not _declares_any(tools[name], pairs):
        return []
    return [_schema_call(name, pairs, tools[name], "element")]


def _element_frames(tools: ToolSchemas) -> re.Pattern[str]:
    names = "|".join(
        re.escape(name) for name in sorted(tools, key=len, reverse=True) if name
    )
    return re.compile(rf"<(?P<name>{names})>(?P<body>.*?)</(?P=name)>", re.DOTALL)


def _fenced_call(rest: str) -> tuple[str, str] | None:
    """V3 and R1: the name on the separator's line, then a fenced JSON body."""

    name, line_break, block = rest.lstrip().partition("\n")
    block = block.strip()
    if not line_break or len(block) < 2 * len(_DS_FENCE):
        return None
    if not (block.startswith(_DS_FENCE) and block.endswith(_DS_FENCE)):
        return None
    source = block[len(_DS_FENCE) : -len(_DS_FENCE)]
    return name.strip(), source.removeprefix("json").strip()


def _parse_deepseek_call(call: str) -> MarkupCall | None:
    parts = _DS_SEPARATOR.split(call)
    if len(parts) != 2:
        return None
    kind, rest = parts[0].strip(), parts[1]
    fenced = _fenced_call(rest) if kind == "function" else None
    if fenced is not None:
        name, source = fenced
    else:
        # V3.1 names the function before the separator. A V3 call whose
        # type is not ``function`` has no name there and fails the check.
        name, source = kind, rest.strip()
    if not _TOOL_NAME.match(name):
        return None
    arguments = _arguments_object(source)
    if arguments is None:
        return None
    return MarkupCall(name=name, arguments=arguments, markup="deepseek")


def _parse_deepseek(body: str) -> list[MarkupCall] | None:
    calls: list[MarkupCall] = []
    cursor = 0
    while cursor < len(body):
        match = _DS_CALL.match(body, cursor)
        if match is None or len(calls) >= dsml.MAX_CALLS_PER_FRAME:
            return None
        call = _parse_deepseek_call(match.group("call"))
        if call is None:
            return None
        calls.append(call)
        cursor = match.end()
    return calls or None


def _recover_frames(
    text: str,
    frames: re.Pattern[str],
    parse: Callable[[re.Match[str], bool], list[MarkupCall] | None],
    budget: int,
    *,
    tag: bool,
) -> tuple[list[MarkupCall], str, int]:
    """Read each frame, given whether it is an example once calls are taken out.

    For a protocol ``tag`` only a fenced block shows one.
    """

    calls: list[MarkupCall] = []
    pieces: list[str] = []
    unparsed = 0
    cursor = 0
    removed = 0
    code = CodeFences().read(text, quotes=not tag)
    for frame in frames.finditer(text):
        parsed = (
            parse(
                frame,
                (code.inside if tag else code.shown)(frame.start() - removed),
            )
            if len(frame.group(0)) <= dsml.MAX_FRAME_CHARACTERS
            else None
        )
        if parsed == []:
            # Markup that only resembles a frame (prose about a tag): not a
            # call, and not a frame Core failed to read.
            continue
        if parsed is None or len(calls) + len(parsed) > budget:
            unparsed += 1
            continue
        calls.extend(parsed)
        pieces.append(text[cursor : frame.start()])
        cursor = frame.end()
        # Backticks in a call's arguments are not the reply's own.
        removed += len(frame.group(0))
        code = CodeFences().read("".join([*pieces, text[cursor:]]), quotes=not tag)
    pieces.append(text[cursor:])
    return calls, "".join(pieces), unparsed


def _recover(
    text: str, *, tagged: bool, tools: ToolSchemas | None = None
) -> MarkupRecovery:
    found = dsml.recover(text)
    calls = [
        MarkupCall(name=call.name, arguments=call.arguments, markup="dsml")
        for call in found.calls
    ]
    remaining = found.text
    unparsed = found.unparsed_frames
    grammars: list[
        tuple[
            str,
            re.Pattern[str],
            Callable[[re.Match[str], bool], list[MarkupCall] | None],
        ]
    ] = [
        (
            "tool\u2581calls\u2581begin",
            _DS_FRAME,
            lambda frame, _fenced: _parse_deepseek(frame.group("body")),
        )
    ]
    if tagged:
        grammars.insert(
            0,
            (
                _GLM_OPEN,
                _GLM_FRAME,
                lambda frame, fenced: _parse_tool_call(frame, fenced, tools),
            ),
        )
        if tools:
            grammars.append(
                (
                    "<parameter",
                    _PARAMETER_RUN,
                    lambda frame, fenced: _parse_parameters(frame, fenced, tools),
                )
            )
            grammars.append(
                (
                    "<",
                    _element_frames(tools),
                    lambda frame, fenced: _parse_element(frame, fenced, tools),
                )
            )
    for marker, frames, parse in grammars:
        if marker not in remaining:
            continue
        recovered, rest, missed = _recover_frames(
            remaining,
            frames,
            parse,
            dsml.MAX_CALLS_PER_MESSAGE - len(calls),
            tag=marker not in {"<parameter", "<"},
        )
        calls.extend(recovered)
        unparsed += missed
        if recovered:
            remaining = rest
    return MarkupRecovery(
        calls=calls,
        # Removing a frame can leave the blank lines that surrounded it.
        text=remaining.strip() if calls else text,
        unparsed_frames=unparsed,
    )


def recover(text: str, tools: ToolSchemas | None = None) -> MarkupRecovery:
    """Read every complete native tool frame in ``text`` back into tool calls.

    ``tools`` are the input schemas of the tools the request offered. The
    XML shapes no template defines are read only against them.
    """

    return _recover(text, tagged=True, tools=tools)


def recover_reasoning(text: str) -> MarkupRecovery:
    """Read complete DSML and DeepSeek special-token frames from reasoning.

    DeepSeek V4 sometimes writes its call into the reasoning channel instead of
    ``tool_calls``, leaving a reply with no answer and no call. Only the two
    grammars that are never prose are read here: a thought may well draft or
    discuss a GLM or Qwen ``<tool_call>`` tag without meaning to make the call.
    """

    return _recover(text, tagged=False)


# What survives of a DSML frame when a route strips the protocol's special
# tokens: bare closing tags in the order the frame closes them.
_STRIPPED_CLOSE = re.compile(
    r"</(?:[|\uff5c]DSML[|\uff5c]\s*)?(?:parameter|invoke|(?:tool_|function_)?calls)>"
)


def control_fragment(text: str) -> bool:
    """Whether ``text`` holds DSML or DeepSeek tool markup Core could not read.

    It is evidence for a diagnosis, never a call: a frame whose opening tags
    were stripped cannot be read back into one.
    """

    if dsml.frame_start(text) is not None or _deepseek_start(text) is not None:
        return True
    closes = {match.group(0) for match in _STRIPPED_CLOSE.finditer(text)}
    return len(closes) >= 2
