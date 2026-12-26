"""Shared secret redaction and terminal-safe display encoding.

``redact_text`` hides only secrets with unmistakable structure: PEM private-key
blocks, ``Bearer`` credentials, JWTs and known-prefix provider tokens. Tool
output, source, configs and ``strings`` dumps pass through it; the
``key=value`` heuristics it no longer applies matched ordinary research output.

``redact_text_strict`` adds those heuristics (labeled ``password=``/``token:``
values, secret URL query parameters and ``Basic`` credentials) for the few
callers that wrap Core's own connections or errors, write diagnostics, or
publish text outside Nebula.

Both are fast on text with nothing to hide: one scan of the lowercased text
decides whether any pattern can match before a pattern runs.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field

# A private key and a JWT are searched in steps (``_private_key_spans``,
# ``_jwt_spans``). One pattern for either takes quadratic time on text that
# repeats its beginning, and ``re`` lets nothing else run meanwhile.
_PRIVATE_KEY_BEGIN = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_PRIVATE_KEY_END = re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY-----")
_BEARER_TOKEN = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}")
_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b")
_JWT_START = re.compile(r"\beyJ")
# Whole runs of three or more dotted segments, the only text that holds a JWT.
_DOTTED = re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+){2,}")
_KNOWN_TOKEN = re.compile(
    r"\b(?:AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{20,}|"
    r"github_pat_[A-Za-z0-9_]{22,}|sk-[A-Za-z0-9_-]{20,}|"
    r"AIza[0-9A-Za-z_-]{35}|xox[abeprs]-[A-Za-z0-9-]{10,})\b"
)
# Strict-only heuristics. They also match ordinary research output (``strings``
# dumps, configs, source), so only ``redact_text_strict`` applies them.
# A Basic credential pair is base64 (mixed case, digits, "+", "/" or "="),
# which prose such as "Basic authentication" is not.
_BASIC_AUTH = re.compile(
    r"\b(?i:basic)\s+(?=[A-Za-z0-9+/]*(?:[0-9+/=]|[a-z][A-Z]))"
    r"[A-Za-z0-9+/]{12,}={0,2}"
)
_QUERY_SECRET = re.compile(
    r"(?i)([?&](?:key|api[_-]?key|apikey|token|access[_-]?token|auth[_-]?token|"
    r"auth|sig|signature|secret|client[_-]?secret|password|passwd)=)"
    r"(?!\[REDACTED)[^&\s\"'#<>]{12,}"
)
_LABELED_SECRET = re.compile(
    r"(?i)(\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|token|"
    r"aws[_-]?secret[_-]?access[_-]?key|client[_-]?secret|password|"
    r"passwd|secret)\b\s*[:=]\s*[\"']?)(?!\[REDACTED)[^\s\"',;]{8,}"
)

# Prefilters run on ``value.lower()``: one plain alternation of lowercase
# literals is several times faster than a ``(?i)`` one. Every match of a
# pattern contains one of its literals once lowercased, so a miss proves that
# no pattern can match and the text is returned untouched.
_OBVIOUS_TRIGGERS = re.compile(
    r"private key|bearer|eyj|akia|gh[pousr]_|github_pat_|sk-|aiza|xox[abeprs]-"
)
# ``key`` covers api_key, apikey and aws_secret_access_key; ``auth`` covers
# auth_token and ``?auth=``; ``sig`` covers ``signature``.
_STRICT_TRIGGERS = re.compile(r"basic|key|token|auth|sig|secret|passw")
# Under ``re``'s IGNORECASE these also match an ASCII letter of a ``(?i)``
# pattern, but ``str.lower`` does not map them onto it: fold them first.
_IGNORECASE_FOLDS = str.maketrans({"İ": "i", "ı": "i", "ſ": "s"})


def _lowered(value: str) -> str:
    if value.isascii():
        return value.lower()
    return value.translate(_IGNORECASE_FOLDS).lower()


_BIDI_CONTROLS = {
    "؜",
    "‎",
    "‏",
    "‪",
    "‫",
    "‬",
    "‭",
    "‮",
    "⁦",
    "⁧",
    "⁨",
    "⁩",
}
# Every character ``sanitize_display_text`` changes: C0 controls except
# newline and tab (carriage return included), DEL, and the bidi controls.
_UNSAFE_DISPLAY = re.compile(
    "[\x00-\x08\x0b-\x1f\x7f" + "".join(sorted(_BIDI_CONTROLS)) + "]"
)
_DISPLAY_TABLE: dict[int, str] = {
    codepoint: f"<0x{codepoint:02X}>"
    for codepoint in (*range(32), 127)
    if codepoint not in (ord("\n"), ord("\t"))
}
_DISPLAY_TABLE[ord("\r")] = "\n"
_DISPLAY_TABLE.update(
    {ord(character): f"<U+{ord(character):04X}>" for character in _BIDI_CONTROLS}
)


# Longer than any token the patterns below look for in practice.
SECRET_TAIL_BYTES = 4_096
_TOKEN_TAIL = re.compile(rb"(?:(?i:bearer)\s+)?[A-Za-z0-9._~+/=-]+\Z|(?i:bearer)\s+\Z")

# A begun key without its END line; its BEGIN line itself may be unfinished.
_OPEN_PRIVATE_KEY = re.compile(
    rb"-----BEGIN [A-Z0-9 ]*(?:PRIVATE KEY-{1,5}(?:(?!-----END [A-Z0-9 ]*PRIVATE KEY-----).)*)?\Z",
    re.DOTALL,
)


def held_token_bytes(value: bytes) -> int:
    """How many bytes at the end of ``value`` could begin a secret.

    For a caller that redacts a longer text in parts: the unfinished last word,
    or a private key whose end is not in this part.
    """

    start = max(0, len(value) - SECRET_TAIL_BYTES)
    match = _TOKEN_TAIL.search(value, start)
    held = len(value) - match.start() if match is not None else 0
    key = _OPEN_PRIVATE_KEY.search(value, max(0, value.rfind(b"-----BEGIN ")))
    return held if key is None else max(held, len(value) - key.start())


def _private_key_spans(value: str) -> Iterator[tuple[int, int]]:
    position = 0
    while begin := _PRIVATE_KEY_BEGIN.search(value, position):
        end = _PRIVATE_KEY_END.search(value, begin.end())
        if end is None:
            return
        position = end.end()
        yield begin.start(), position


def _jwt_spans(value: str) -> Iterator[tuple[int, int]]:
    """What ``_JWT.finditer`` finds, looking at each segment once.

    Whether a JWT starts in a segment depends on the two after it, so when the
    first ``eyJ`` of a segment starts none, no later one in it does.
    """

    for run in _DOTTED.finditer(value):
        position, end = run.span()
        while (first := value.find(".", position, end)) >= 0:
            if value.find(".", first + 1, end) < 0:
                break
            start = _JWT_START.search(value, position, first)
            token = _JWT.match(value, start.start()) if start else None
            if token is None:
                position = first + 1
            else:
                position = token.end()
                yield token.span()


def _replaced(value: str, spans: Iterator[tuple[int, int]], label: str) -> str:
    parts: list[str] = []
    position = 0
    for start, end in spans:
        parts += value[position:start], label
        position = end
    return "".join(parts) + value[position:] if parts else value


def _without_private_keys(value: str) -> str:
    return _replaced(value, _private_key_spans(value), "[REDACTED PRIVATE KEY]")


def _without_jwts(value: str) -> str:
    return _replaced(value, _jwt_spans(value), "[REDACTED JWT]")


def redact_text(value: str) -> str:
    """Hide PEM private keys, Bearer values, JWTs and known-prefix tokens.

    The patterns run in sequence rather than as one alternation: a known-prefix
    token can run into a following ``-----BEGIN`` marker, and a single leftmost
    scan would then consume the marker and leave the key body visible.
    """

    if _OBVIOUS_TRIGGERS.search(_lowered(value)) is None:
        return value
    redacted = _without_private_keys(value)
    redacted = _BEARER_TOKEN.sub("Bearer [REDACTED]", redacted)
    redacted = _without_jwts(redacted)
    return _KNOWN_TOKEN.sub("[REDACTED TOKEN]", redacted)


def redact_text_strict(value: str) -> str:
    """``redact_text`` plus the labeled, URL-query and Basic heuristics.

    For Core's own errors and connections (provider, MCP, harness-process and
    host-service failures, whose text can carry Core's credentials),
    diagnostics, and text published outside Nebula. Never for tool output.
    The passes run in the order redaction always used.
    """

    lowered = _lowered(value)
    obvious = _OBVIOUS_TRIGGERS.search(lowered) is not None
    strict = _STRICT_TRIGGERS.search(lowered) is not None
    redacted = value
    if obvious:
        redacted = _without_private_keys(redacted)
        redacted = _BEARER_TOKEN.sub("Bearer [REDACTED]", redacted)
    if strict:
        redacted = _BASIC_AUTH.sub("Basic [REDACTED]", redacted)
    if obvious:
        redacted = _without_jwts(redacted)
        redacted = _KNOWN_TOKEN.sub("[REDACTED TOKEN]", redacted)
    if strict:
        redacted = _QUERY_SECRET.sub(r"\1[REDACTED]", redacted)
        redacted = _LABELED_SECRET.sub(r"\1[REDACTED]", redacted)
    return redacted


def sanitize_display_text(value: str) -> str:
    """Make control sequences visible without changing stored raw bytes."""

    if _UNSAFE_DISPLAY.search(value) is None:
        return value
    return value.translate(_DISPLAY_TABLE)


_WHITESPACE_BACKOFF = 512


def _safe_cut(buffer: str, cut: int) -> int:
    """Move ``cut`` back so it never falls inside a secret.

    Half a secret no longer matches its pattern, so the part emitted first
    would leave unredacted. A private key is held from its BEGIN marker until
    its whole block has arrived; a Bearer value, JWT or token that spans the
    cut is held from its start.
    """

    if cut <= 0 or _OBVIOUS_TRIGGERS.search(_lowered(buffer)) is None:
        return max(cut, 0)
    # Prefer to cut at whitespace: a cut inside a run of token characters can
    # also create a match that the whole text does not have.
    for index in range(cut - 1, max(cut - _WHITESPACE_BACKOFF, 0) - 1, -1):
        if buffer[index].isspace():
            cut = index + 1
            break
    begin = _PRIVATE_KEY_BEGIN.search(buffer)
    while begin is not None and begin.start() < cut:
        end = _PRIVATE_KEY_END.search(buffer, begin.end())
        if end is None or end.end() > cut:
            cut = begin.start()
            break
        begin = _PRIVATE_KEY_BEGIN.search(buffer, end.end())
    moved = True
    while moved and cut > 0:
        moved = False
        for spans in (
            (match.span() for match in _BEARER_TOKEN.finditer(buffer)),
            _jwt_spans(buffer),
            (match.span() for match in _KNOWN_TOKEN.finditer(buffer)),
        ):
            for first, last in spans:
                if first >= cut:
                    break
                if last > cut:
                    cut = first
                    moved = True
                    break
    return cut


@dataclass
class StatefulRedactor:
    """Redact arbitrary chunks without leaking tokens split at boundaries."""

    carry_characters: int = 4096
    _held: list[str] = field(default_factory=list)
    _size: int = 0
    _scan_at: int = 0

    def feed(self, value: str) -> str:
        self._held.append(value)
        self._size += len(value)
        if self._size <= max(self.carry_characters, self._scan_at):
            return ""
        buffer = "".join(self._held)
        cut = _safe_cut(buffer, len(buffer) - self.carry_characters)
        self._held, self._size = [buffer[cut:]], len(buffer) - cut
        # A secret that is still arriving holds everything back. Looking again
        # only once the text has doubled keeps a very long one linear.
        self._scan_at = 0 if cut else 2 * self._size
        return sanitize_display_text(redact_text(buffer[:cut]))

    def finish(self) -> str:
        value = sanitize_display_text(redact_text("".join(self._held)))
        self._held, self._size, self._scan_at = [], 0, 0
        return value


def redacted_display(value: str) -> str:
    return sanitize_display_text(redact_text(value))


__all__ = [
    "StatefulRedactor",
    "redact_text",
    "redact_text_strict",
    "redacted_display",
    "sanitize_display_text",
]
