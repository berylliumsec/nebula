import random
import re
import time

import pytest

from nebula.v3 import redaction
from nebula.v3.redaction import (
    StatefulRedactor,
    redact_text,
    redact_text_strict,
    sanitize_display_text,
)

# The implementation before the fast path, kept verbatim as the oracle.
_OLD_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?"
    r"-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)
_OLD_BEARER_TOKEN = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}")
_OLD_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b")
_OLD_BASIC_AUTH = re.compile(
    r"\b(?i:basic)\s+(?=[A-Za-z0-9+/]*(?:[0-9+/=]|[a-z][A-Za-z0-9+/]*[A-Z]))"
    r"[A-Za-z0-9+/]{12,}={0,2}"
)
_OLD_KNOWN_TOKEN = re.compile(
    r"\b(?:AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{20,}|"
    r"github_pat_[A-Za-z0-9_]{22,}|sk-[A-Za-z0-9_-]{20,}|"
    r"AIza[0-9A-Za-z_-]{35}|xox[abeprs]-[A-Za-z0-9-]{10,})\b"
)
_OLD_QUERY_SECRET = re.compile(
    r"(?i)([?&](?:key|api[_-]?key|apikey|token|access[_-]?token|auth[_-]?token|"
    r"auth|sig|signature|secret|client[_-]?secret|password|passwd)=)"
    r"(?!\[REDACTED)[^&\s\"'#<>]{12,}"
)
_OLD_LABELED_SECRET = re.compile(
    r"(?i)(\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|token|"
    r"aws[_-]?secret[_-]?access[_-]?key|client[_-]?secret|password|"
    r"passwd|secret)\b\s*[:=]\s*[\"']?)(?!\[REDACTED)[^\s\"',;]{8,}"
)
_OLD_BIDI = set("؜‎‏‪‫‬‭‮⁦⁧⁨⁩")


def old_redact_text(value: str) -> str:
    redacted = _OLD_PRIVATE_KEY.sub("[REDACTED PRIVATE KEY]", value)
    redacted = _OLD_BEARER_TOKEN.sub("Bearer [REDACTED]", redacted)
    redacted = _OLD_BASIC_AUTH.sub("Basic [REDACTED]", redacted)
    redacted = _OLD_JWT.sub("[REDACTED JWT]", redacted)
    redacted = _OLD_KNOWN_TOKEN.sub("[REDACTED TOKEN]", redacted)
    redacted = _OLD_QUERY_SECRET.sub(r"\1[REDACTED]", redacted)
    return _OLD_LABELED_SECRET.sub(r"\1[REDACTED]", redacted)


def old_redact_obvious(value: str) -> str:
    """The old passes for the patterns ``redact_text`` keeps, in order."""

    redacted = _OLD_PRIVATE_KEY.sub("[REDACTED PRIVATE KEY]", value)
    redacted = _OLD_BEARER_TOKEN.sub("Bearer [REDACTED]", redacted)
    redacted = _OLD_JWT.sub("[REDACTED JWT]", redacted)
    return _OLD_KNOWN_TOKEN.sub("[REDACTED TOKEN]", redacted)


def old_sanitize_display_text(value: str) -> str:
    safe: list[str] = []
    for character in value:
        codepoint = ord(character)
        if character in {"\n", "\t"}:
            safe.append(character)
        elif character == "\r":
            safe.append("\n")
        elif character in _OLD_BIDI:
            safe.append(f"<U+{codepoint:04X}>")
        elif codepoint < 32 or codepoint == 127:
            safe.append(f"<0x{codepoint:02X}>")
        else:
            safe.append(character)
    return "".join(safe)


JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
    ".eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
)
PEM = (
    "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAu1SU1LfVLPHCozMxH2Mo\n"
    "-----END RSA PRIVATE KEY-----"
)
SK_KEY = "sk-proj-abcdefghijklmnopqrstuvwxyz012345"

STRICT_CASES = [
    (
        "GET https://generativelanguage.googleapis.com/v1beta/models"
        "?key=AIzaSyD-abcdefghijklmnopqrstuvwxyz01234 404",
        "GET https://generativelanguage.googleapis.com/v1beta/models"
        "?key=[REDACTED TOKEN] 404",
    ),
    (
        "fetch https://api.example.test/v1/items?token=9f8e7d6c5b4a3f2e1d0c&page=2",
        "fetch https://api.example.test/v1/items?token=[REDACTED]&page=2",
    ),
    (
        "curl -H 'Authorization: Basic dXNlcjpwYXNzd29yZA==' https://example.test",
        "curl -H 'Authorization: Basic [REDACTED]' https://example.test",
    ),
    ("Authorization: Basic dXNlcjpwYXNz", "Authorization: Basic [REDACTED]"),
    (
        "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        "AWS_SECRET_ACCESS_KEY=[REDACTED]",
    ),
    (
        "slack token xoxb-1234567890-abcdefghijkl expired",
        "slack token [REDACTED TOKEN] expired",
    ),
    (
        "use github_pat_11ABCDEFG0123456789abcdefghijklmnopqrstuvwxyz to clone",
        "use [REDACTED TOKEN] to clone",
    ),
    ("token: 1234567890abcdef", "token: [REDACTED]"),
]

ORDINARY_TEXT = [
    "Basic authentication is enabled for the proxy",
    "HTTP Basic Authentication failed",
    "max_tokens=4096 and the token count exceeded the window",
    "https://example.test/search?q=firewall&page=2",
    "ghp_abcdefghijklmnopqrstuvwxyz0123 stays a known token",
]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"session {JWT} ok", "session [REDACTED JWT] ok"),
        (f"OPENAI_API_KEY {SK_KEY}", "OPENAI_API_KEY [REDACTED TOKEN]"),
        (f"key:\n{PEM}\nafter", "key:\n[REDACTED PRIVATE KEY]\nafter"),
        ("Authorization: Bearer abcdefghijklmnop", "Authorization: Bearer [REDACTED]"),
        ("aws AKIAABCDEFGHIJKLMNOP", "aws [REDACTED TOKEN]"),
        (
            "slack token xoxb-1234567890-abcdefghijkl expired",
            "slack token [REDACTED TOKEN] expired",
        ),
        (
            "use github_pat_11ABCDEFG0123456789abcdefghijklmnopqrstuvwxyz to clone",
            "use [REDACTED TOKEN] to clone",
        ),
    ],
)
def test_obvious_secrets_are_still_redacted(text: str, expected: str) -> None:
    assert redact_text(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "password=hunter2hunter2",
        "https://x/?sig=abcdefabcdef12",
        "Basic dXNlcjpwYXNzd29yZA==",
        "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        "token: 1234567890abcdef",
        "fetch https://api.example.test/v1/items?token=9f8e7d6c5b4a3f2e1d0c&page=2",
        *ORDINARY_TEXT[:4],
    ],
)
def test_heuristic_shapes_are_preserved_verbatim(text: str) -> None:
    assert redact_text(text) == text


@pytest.mark.parametrize(("text", "expected"), STRICT_CASES)
def test_strict_redaction_keeps_every_old_shape(text: str, expected: str) -> None:
    assert redact_text_strict(text) == expected


@pytest.mark.parametrize("text", ORDINARY_TEXT)
def test_strict_redaction_leaves_ordinary_text_alone(text: str) -> None:
    expected = text.replace("ghp_abcdefghijklmnopqrstuvwxyz0123", "[REDACTED TOKEN]")
    assert redact_text_strict(text) == expected


_FRAGMENTS = [
    "Bearer ",
    "bEaReR\t",
    "BEARER  ",
    "Basic ",
    "BASIC ",
    "basıc ",
    "eyJ",
    "eyj",
    "EYJ",
    ".",
    "AKIA",
    "akia",
    "ghp_",
    "gho_",
    "ghu_",
    "ghs_",
    "ghr_",
    "GHP_",
    "github_pat_",
    "sk-",
    "SK-",
    "AIza",
    "aiza",
    "xoxb-",
    "xoxa-",
    "XOXP-",
    "-----BEGIN PRIVATE KEY-----\n",
    "-----BEGIN EC PRIVATE KEY-----",
    "-----END PRIVATE KEY-----",
    "-----end private key-----",
    "PRIVATE KEY",
    "password=",
    "PASSWORD: ",
    "paſſword=",
    "passwd=",
    "token=",
    "TOKEN:",
    "toKen = '",
    "secret=",
    "client_secret=",
    "aws_secret_access_key=",
    "api_key=",
    "apikey=",
    "?key=",
    "&sig=",
    "&SIGNATURE=",
    "?auth=",
    "&access-token=",
    "K",
    "İ",
    "ı",
    "ſ",
    "\r",
    "\r\n",
    "\x00",
    "\x1b[31m",
    "\x7f",
    "‮",
    "⁦",
    "؜",
    "\t",
    "\n",
    " ",
    '"',
    "'",
    ",",
    ";",
    "&",
    "#",
    "=",
    ":",
    "-",
    "_",
    "/",
    "+",
    "==",
    "[REDACTED]",
    "λ",
    "🛰",
]
_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-./+="


def _random_text(rng: random.Random) -> str:
    parts = []
    for _ in range(rng.randint(0, 14)):
        if rng.random() < 0.55:
            parts.append(rng.choice(_FRAGMENTS))
        else:
            parts.append(
                "".join(rng.choice(_ALPHABET) for _ in range(rng.randint(1, 48)))
            )
    return "".join(parts)


def _fixtures() -> list[str]:
    values = [text for text, _ in STRICT_CASES] + ORDINARY_TEXT
    values += [
        JWT,
        f"{JWT}",
        f"x{JWT}",
        PEM,
        f"prefix {PEM} suffix {PEM}",
        "-----BEGIN PRIVATE KEY-----\nunterminated\n",
        f"sk-{'a' * 20}-----BEGIN PRIVATE KEY-----\nbody\n-----END PRIVATE KEY-----",
        f"Bearer {JWT}",
        f"bearer {SK_KEY}",
        "AKIAABCDEFGHIJKLMNOP",
        "AKIAABCDEFGHIJKLMNO",
        "‮gnp.exe\r\nline\x00end\x7f",
        "",
    ]
    return values


def test_new_redaction_matches_the_old_passes_it_kept():
    rng = random.Random(1664)
    values = _fixtures() + [_random_text(rng) for _ in range(30_000)]
    for value in values:
        assert redact_text(value) == old_redact_obvious(value), repr(value)
        assert redact_text_strict(value) == old_redact_text(value), repr(value)
        assert sanitize_display_text(value) == old_sanitize_display_text(value), repr(
            value
        )


def test_every_control_and_bidi_character_is_escaped_as_before():
    every = "".join(chr(codepoint) for codepoint in range(0x2100))
    assert sanitize_display_text(every) == old_sanitize_display_text(every)


@pytest.mark.parametrize("chunk", range(1, 48))
def test_stateful_redactor_redacts_a_key_split_at_any_chunk_boundary(chunk: int):
    # Before the fix, a cut that landed inside the BEGIN marker emitted half
    # of it, and the key after it was never redacted.
    redactor = StatefulRedactor(carry_characters=64)
    text = "a" * 100 + PEM + "b" * 100
    output = "".join(
        redactor.feed(text[i : i + chunk]) for i in range(0, len(text), chunk)
    )
    output += redactor.finish()
    assert output == "a" * 100 + "[REDACTED PRIVATE KEY]" + "b" * 100


def test_stateful_redactor_streams_what_whole_text_redaction_returns():
    rng = random.Random(1665)
    for _ in range(200):
        text = "".join(
            rng.choice([PEM, JWT, SK_KEY, "\r\n", _random_text(rng), "x" * 900])
            for _ in range(rng.randint(1, 30))
        )
        redactor = StatefulRedactor()
        output = []
        position = 0
        while position < len(text):
            size = rng.randint(1, 700)
            output.append(redactor.feed(text[position : position + size]))
            position += size
        output.append(redactor.finish())
        expected = old_sanitize_display_text(old_redact_obvious(text))
        assert "".join(output) == expected


def test_clean_tool_output_takes_the_fast_path():
    words = [
        "mov",
        "rax",
        "0x7fff1234",
        "call",
        "_objc_msgSend",
        "error:",
        "warning:",
        "func_401000",
        "jmp",
        "ret",
        "/usr/lib/libSystem.B.dylib",
        "ldr",
        "x0",
        "[sp,#16]",
    ]
    rng = random.Random(7)
    lines = [" ".join(rng.choice(words) for _ in range(12)) for _ in range(20_000)]

    def elapsed(function) -> float:
        start = time.perf_counter()
        for line in lines:
            function(line)
        return time.perf_counter() - start

    assert elapsed(redact_text) * 3 < elapsed(old_redact_text)
    assert elapsed(sanitize_display_text) * 3 < elapsed(old_sanitize_display_text)


def test_hostile_repetitions_are_redacted_in_linear_time():
    started = time.monotonic()
    for unit in (
        "eyJa-",
        "eyJa.",
        "a.eyJa ",
        "-----BEGIN PRIVATE KEY-----",
        "-----BEGIN ",
    ):
        redact_text(unit * 100_000)
        StatefulRedactor().feed(unit * 20_000)
    redact_text_strict("basic " + "a" * 300_000)
    assert time.monotonic() - started < 10


def test_one_very_long_token_is_streamed_in_linear_time():
    redactor = StatefulRedactor()
    started = time.monotonic()
    shown = [redactor.feed("Bearer " + "a" * 4096)]
    shown += [redactor.feed("a" * 4096) for _ in range(1000)]
    shown.append(redactor.feed(" done\n" + "b" * 5000))
    shown.append(redactor.finish())
    assert time.monotonic() - started < 2
    assert "".join(shown) == "Bearer [REDACTED] done\n" + "b" * 5000


def test_stepwise_search_finds_what_the_whole_patterns_found():
    jwt = re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b")
    key = re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?"
        r"-----END [A-Z0-9 ]*PRIVATE KEY-----",
        re.DOTALL,
    )
    pieces = (
        ["eyJ", "eyJa", "a", "-", "--", "_", ".", ".", ".", " ", "é", "/", "\n"],
        ["-----BEGIN PRIVATE KEY-----", "-----END RSA PRIVATE KEY-----", "-----", "x"],
    )
    random_source = random.Random(82)
    for _ in range(20_000):
        value = "".join(random_source.choices(pieces[0], k=14))
        assert list(redaction._jwt_spans(value)) == [
            match.span() for match in jwt.finditer(value)
        ], value
        value = "".join(random_source.choices(pieces[1], k=8))
        assert list(redaction._private_key_spans(value)) == [
            match.span() for match in key.finditer(value)
        ], value
