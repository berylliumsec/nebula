"""What an engagement bundle shows of recorded headers, tool data and text.

A bundle leaves this Core, so a header keeps its value only when its name is
known to carry no credential. Names are free to choose (X-Pin, X-AuthKey), so
no list of credential names is ever complete.
"""

from __future__ import annotations

import json
import re
from typing import Any

from .redaction import redact_text_strict

REDACTED = "[redacted]"

_HARMLESS_HEADERS = frozenset(
    """
    accept accept-charset accept-encoding accept-language accept-patch accept-post
    accept-ranges age allow alt-svc cache-control connection content-disposition
    content-encoding content-language content-length content-location content-range
    content-security-policy content-security-policy-report-only content-type date dnt
    etag expect expect-ct expires forwarded host if-match if-modified-since
    if-none-match if-range if-unmodified-since keep-alive last-modified link location
    origin permissions-policy pragma priority range referer referrer-policy refresh
    retry-after sec-gpc sec-websocket-extensions sec-websocket-version server
    server-timing strict-transport-security te timing-allow-origin trailer
    transfer-encoding upgrade upgrade-insecure-requests user-agent vary via
    x-aspnet-version x-aspnetmvc-version x-cache x-content-type-options
    x-dns-prefetch-control x-forwarded-for x-forwarded-host x-forwarded-port
    x-forwarded-proto x-frame-options x-generator x-permitted-cross-domain-policies
    x-powered-by x-real-ip x-requested-with x-robots-tag x-ua-compatible
    x-xss-protection :authority :method :path :scheme :status
    """.split()
)
_HARMLESS_PREFIXES = ("access-control-", "cross-origin-", "sec-ch-ua", "sec-fetch-")

# Field names, compared without case and separators: headers, requestHeaders,
# request-headers, raw_headers, response_header_lines, cookie, setCookie.
_HEADER_FIELD = re.compile(r"headers?(?:lines?|list|raw|text|string|map)?\Z")
_COOKIE_FIELD = re.compile(r"cookies?2?(?:list|raw|text|string|map|jar|header)?\Z")
_PAIR_NAMES = ("name", "key", "header", "field")
_PAIR_VALUES = ("value", "values", "val")

_AUTH_SCHEME = re.compile(
    r"\s*(?:basic|bearer|digest|negotiate|ntlm|token|apikey|dpop)\s+\S", re.IGNORECASE
)
_URL_SECRET = re.compile(
    r"([?&;#][^=&;#\s]*(?:token|key|secret|sig|pass|pwd|auth|sess|sid|jwt|code|otp"
    r"|pin|ticket)[^=&;#\s]*=)[^&;#\s\"'<>]+",
    re.IGNORECASE,
)
_URL_USER = re.compile(r"(://)[^/@\s\"'<>]+@")
_HEADER_LINE = re.compile(
    r"(\s*(?:[<>*]\s?)?)(:?[A-Za-z0-9!#$%&'*+.^_`|~-]+)\s*:(.*)\Z"
)
# A request or status line, which starts the header block of an HTTP message.
_START_LINE = re.compile(
    r"\s*(?:[<>*]\s?)?(?:[A-Z]{3,10} \S+ HTTP/\d(?:\.\d)?|HTTP/\d(?:\.\d)? \d{3}\b.*)\s*\Z"
)
# A line of a header field without a colon: the name of a header or column.
_PLAIN_NAME = re.compile(r"[A-Za-z _-]{0,40}\Z")

# In text a colon is no proof of a header, so outside an HTTP message only
# these names count: every X- header that is not harmless, and known carriers.
_TEXT_NAME = (
    r"(?:x-[a-z0-9_-]+|(?:proxy-)?authorization|(?:set-)?cookies?2?|dpop"
    r"|(?:api|access|auth|private|session|csrf|xsrf|id|refresh)[-_]?(?:key|token))"
)
_CREDENTIAL_KEY = re.compile(_TEXT_NAME + r"\Z")
# "\n" may also be written out, as in a printed bytes value.
_TEXT_LINE = re.compile(
    rf"((?:^|\\n)[ \t]*(?:[<>*][ \t]?)?)({_TEXT_NAME})([ \t]*:[ \t]*)"
    r"((?!\\[rn])\S(?:(?!\\[rn])[^\r\n])*)",
    re.IGNORECASE | re.MULTILINE,
)
# A quote, escaped or not, and what it encloses. Neither needs the closing
# quote: tool output may be cut.
_QUOTE = r"\\{0,7}[\"']"
# "Authorization": "..." and ("X-Pin", '...') in source or cut JSON.
_TEXT_PAIR = re.compile(
    rf"(({_QUOTE})({_TEXT_NAME})\2\]?\s*[:,=]\s*\[?\s*({_QUOTE}))"
    r"(?!value\4\s*:)(?:(?!\4)(?:\\.|.))*",
    re.IGNORECASE,
)
_TEXT_NAMED_VALUE = re.compile(
    rf"(({_QUOTE})(?:name|key)\2\s*:\s*\2({_TEXT_NAME})\2\s*,\s*"
    rf"\2value\2\s*:\s*({_QUOTE}))(?:(?!\4)(?:\\.|.))*",
    re.IGNORECASE,
)
_SHELL_HEADER = re.compile(
    rf"((?<!\S)(?:-H|--header|--proxy-header)[ =]?({_QUOTE})?)"
    r"([A-Za-z0-9_-]+:(?!//)(?(2)(?:(?!\2).)*|\S*))"
)
_CURL_LOGIN = re.compile(
    r"((?<!\S)(?:-b|--cookie|-[a-zA-Z]{0,8}u|--user|-U|--proxy-user|--oauth2-bearer)[ =]?"
    rf"({_QUOTE})?)(?(2)(?:(?!\2).)*|[^\s\"'\\]+)"
)

# "Authorization='Bearer ...'" however the tool or language writes it.
_TEXT_AUTH = re.compile(
    r"(authorization\W{1,8}(?:basic|bearer|digest|negotiate|ntlm|token|apikey|dpop)[ ]+)"
    r"[^\s\"'\\\])}]+",
    re.IGNORECASE,
)
# curl -v prints an HTTP/2 or HTTP/3 request as "[HTTP/2] [1] [name: value]".
_H2_HEADER = re.compile(
    r"(\[HTTP/[23]\] \[\d+\] \[)(:?[A-Za-z0-9_-]+): ([^\r\n]*)(?=\])"
)

# Arguments and JSON keys that name a secret themselves.
_SECRET_FIELDS = frozenset(
    "password passwd passphrase pwd secret clientsecret token bearertoken".split()
)

# Every pattern above needs one of these in the lowercased text, so most tool
# output is cleaned at the cost of one scan.
_TEXT_TRIGGERS = re.compile(
    r"x-|authorization|cookie|dpop|key|token|header|http/|curl|://|-h[ ='\"\\\\]"
)


def _harmless(name: str) -> bool:
    lowered = name.strip().lower().replace("_", "-")
    return lowered in _HARMLESS_HEADERS or lowered.startswith(_HARMLESS_PREFIXES)


def _is_credential_name(name: str) -> bool:
    lowered = name.strip().lower()
    return _CREDENTIAL_KEY.match(lowered) is not None and not _harmless(lowered)


def _header_text(value: str) -> str:
    if _AUTH_SCHEME.match(value):
        return REDACTED
    value = _URL_USER.sub(rf"\1{REDACTED}@", value)
    return redact_text_strict(_URL_SECRET.sub(rf"\1{REDACTED}", value))


def _header_value(name: str, value: Any) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if not _harmless(name):
        # A group of headers ({"request": {...}}) keeps its names.
        return _headers(value) if isinstance(value, dict) else REDACTED
    if isinstance(value, str):
        # What follows a line break is a header of its own.
        first, *rest = value.splitlines(keepends=True) or [""]
        return _header_text(first) + (_header_lines("".join(rest)) if rest else "")
    if isinstance(value, (list, tuple)):
        return [_header_value(name, item) for item in value]
    return _headers(value) if isinstance(value, dict) else value


def _header_line(line: str) -> str:
    if _START_LINE.match(line):
        return _header_text(line)
    if match := _HEADER_LINE.match(line):
        lead, name, value = match.groups()
        kept = _header_value(name, value) if value.strip() else value
        return f"{lead}{name}:{' ' if kept == REDACTED else ''}{kept}"
    return line if _PLAIN_NAME.match(line) else REDACTED


def _header_lines(text: str) -> str:
    parts: list[str] = []
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        parts += _header_line(body), line[len(body) :]
    return "".join(parts)


def _pair_keys(value: dict[Any, Any]) -> tuple[Any, Any] | None:
    """The keys of a {"name": ..., "value": ...} object."""

    lowered = {key.lower(): key for key in value if isinstance(key, str)}
    name = next((lowered[key] for key in _PAIR_NAMES if key in lowered), None)
    held = next((lowered[key] for key in _PAIR_VALUES if key in lowered), None)
    if name is None or held is None or not isinstance(value[name], str):
        return None
    return name, held


def _headers(value: Any) -> Any:
    """Recorded headers in any shape: only harmless ones keep their value."""

    if isinstance(value, str):
        decoded = _decoded(value)
        if decoded is not None:
            return json.dumps(_headers(decoded), ensure_ascii=False)
        return _header_lines(value)
    if isinstance(value, dict):
        if keys := _pair_keys(value):
            name, held = keys
            return {
                key: _header_value(value[name], item)
                if key == held
                else item
                if key == name
                else clean(item, text=True)
                for key, item in value.items()
            }
        return {key: _header_value(str(key), item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        if _is_flat(value):
            # One (name, value) pair, or names and values in turn.
            return [
                _header_value(value[index - 1], item) if index % 2 else item
                for index, item in enumerate(value)
            ]
        return [_headers(item) for item in value]
    return value


def _is_flat(value: Any) -> bool:
    names = value[::2]
    return (
        len(value) % 2 == 0
        and bool(names)
        and all(isinstance(name, str) and ":" not in name[1:] for name in names)
        and (
            len(value) == 2
            or any(_harmless(name) or _is_credential_name(name) for name in names)
        )
    )


def _cookies(value: Any) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, dict):
        if keys := _pair_keys(value):
            return {
                key: REDACTED if key == keys[1] else item for key, item in value.items()
            }
        return dict.fromkeys(value, REDACTED)
    if isinstance(value, (list, tuple)):
        return [_cookies(item) for item in value]
    return REDACTED


def _decoded(value: str) -> dict[str, Any] | list[Any] | None:
    if value.lstrip()[:1] not in ("{", "["):
        return None
    try:
        decoded = json.loads(value)
    except (ValueError, RecursionError):
        # diagnostic-expected: text that only looks like JSON is cleaned as text.
        return None
    return decoded if isinstance(decoded, (dict, list)) else None


def _text_line(match: re.Match[str]) -> str:
    lead, name, colon, _value = match.groups()
    return match[0] if _harmless(name) else f"{lead}{name}{colon}{REDACTED}"


def _text_pair(match: re.Match[str]) -> str:
    return match[0] if _harmless(match[3]) else match[1] + REDACTED


def clean_text(value: str) -> str:
    """Free text or JSON text without the credentials of headers in it."""

    decoded = _decoded(value)
    if decoded is not None:
        try:
            cleaned = clean(decoded, text=True)
            if cleaned == decoded:
                return value
            return json.dumps(cleaned, ensure_ascii=False)
        except RecursionError:
            # diagnostic-expected: JSON nested too deeply is cleaned as text.
            pass
    if _TEXT_TRIGGERS.search(value.lower()) is None:
        return redact_text_strict(value)
    value = _TEXT_LINE.sub(_text_line, _message_text(value))
    value = _TEXT_PAIR.sub(_text_pair, value)
    value = _TEXT_NAMED_VALUE.sub(_text_pair, value)
    value = _SHELL_HEADER.sub(lambda match: match[1] + _header_line(match[3]), value)
    value = _TEXT_AUTH.sub(rf"\1{REDACTED}", value)
    value = _H2_HEADER.sub(
        lambda match: f"{match[1]}{match[2]}: {_header_value(match[2], match[3])}",
        value,
    )
    value = _URL_USER.sub(rf"\1{REDACTED}@", value)
    if "curl" in value:
        value = _CURL_LOGIN.sub(rf"\1{REDACTED}", value)
    return redact_text_strict(value)


def _message_text(value: str) -> str:
    """Filter the header blocks of HTTP messages, and JSON on lines of its own."""

    parts: list[str] = []
    in_headers = False
    for line in value.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        if _START_LINE.match(body):
            in_headers = True
        elif in_headers and body.strip(" <>*"):
            body = _header_line(body)
        else:
            in_headers = False
            if body.lstrip()[:1] in ("{", "[") and _decoded(body) is not None:
                body = clean_text(body)
        parts += body, line[len(line.rstrip("\r\n")) :]
    return "".join(parts)


def clean(value: Any, *, configuration: bool = False, text: bool = False) -> Any:
    """A record without machine-local auth bindings and header credentials.

    ``configuration`` empties header fields instead: a profile's headers are a
    credential set. ``text`` also cleans the strings, for records that hold
    tool data as JSON text, HTTP messages or commands.
    """

    if isinstance(value, dict):
        if text and (pair := _pair_keys(value)):
            if _is_credential_name(value[pair[0]]):
                return _headers(value)
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            lowered = str(key).lower()
            field = re.sub(r"[^a-z0-9]", "", lowered)
            if (
                "secret_ref" in lowered
                or lowered == "authorization"
                or (configuration and lowered == "headers" and isinstance(item, dict))
            ):
                cleaned[key] = {} if isinstance(item, dict) else None
            elif _COOKIE_FIELD.search(field):
                cleaned[key] = _cookies(item)
            elif _HEADER_FIELD.search(field):
                cleaned[key] = _headers(item)
            elif (
                text
                and isinstance(item, (str, list, tuple))
                and (_is_credential_name(lowered) or field in _SECRET_FIELDS)
            ):
                cleaned[key] = REDACTED
            else:
                cleaned[key] = clean(item, configuration=configuration, text=text)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [clean(item, configuration=configuration, text=text) for item in value]
    return clean_text(value) if text and isinstance(value, str) else value
