"""Recoverable refusals: a tool's typed claim that a refusal has a remedy.

A tool, CLI or project hook that refuses work because of a defect in its own
tooling can say so in a structured signal (schema
``nebula.recoverable_refusal.v1``). When a project enables the feature, Core
treats a captured signal as a reason to keep the goal running: it tells the
agent the remedy instead of blocking the goal, ending the turn on repeated
hook denials, or accepting the agent's own block.

The signal is a claim, not evidence. Core reads it only from tool results and
hook output that Core itself recorded, never from assistant text, and the
project's verifier command must confirm each signal. Anything that
does not parse strictly is ignored, and every failure falls back to the
behaviour without the feature. See ``docs/design/recoverable-refusals.md``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Iterable, Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .diagnostics import record_caught_exception, record_diagnostic
from .domain import ChatGoal, ChatGoalStatus, ChatSession, ChatTurn, Engagement, utc_now
from .storage import NotFoundError, revise_latest

SIGNAL_SCHEMA = "nebula.recoverable_refusal.v1"
# A hook or CLI prints the signal on one stderr line after this marker.
STDERR_MARKER = "NEBULA_RECOVERABLE_REFUSAL"
# Project (Engagement) and conversation (ChatSession) metadata key.
SETTINGS_KEY = "recoverable_refusal"
# Where Core keeps what it captured, on the goal and on the turn.
GOAL_STATE_KEY = "recoverable_refusal"
TURN_SNAPSHOT_KEY = "recoverable_refusals"
# The project event the supervisor (Butler) can query and act on.
EVENT_TYPE = "goal.recoverable_refusal"
# The block reason when an agent keeps hitting the same refusal.
NOT_ACTED_ON_PREFIX = "recoverable refusal not acted on: "
# The block reason once a goal spent its lifetime no-block decisions.
BUDGET_EXHAUSTED_REASON = "recoverable refusal budget exhausted"
# The key Core adds to a tool result that carried a counted signal.
RESULT_NOTICE_KEY = "core_recoverable_refusal"

# Fields a result may echo from the model call itself; never a source.
_MODEL_WRITTEN_KEYS = frozenset({"arguments", "tool_input", "input"})
_MAX_SIGNALS_PER_RESULT = 8
_MAX_PULLED_SIGNALS = 50
# At most this many signals are verified in one decision, newest first.
_MAX_VERIFIED_PER_DECISION = 10
_SOURCE_OUTPUT_BYTES = 1_000_000
_MAX_WALK_NODES = 2_000
_MAX_WALK_DEPTH = 8
_MAX_GOAL_ENTRIES = 20
_MAX_TURN_IDS = 10
_VERIFIER_OUTPUT_BYTES = 4_096


class RefusalRemedy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, populate_by_name=True)

    kind: str = Field(min_length=1, max_length=200)
    open: str = Field(min_length=1, max_length=2_000)
    continue_: str = Field(alias="continue", min_length=1, max_length=2_000)


class RecoverableRefusal(BaseModel):
    """One strictly parsed ``nebula.recoverable_refusal.v1`` signal."""

    model_config = ConfigDict(extra="forbid", strict=True, populate_by_name=True)

    schema_: Literal["nebula.recoverable_refusal.v1"] = Field(alias="schema")
    gate: str = Field(min_length=1, max_length=200)
    scope: str = Field(min_length=1, max_length=200)
    unit: str = Field(min_length=1, max_length=500)
    class_: Literal["process"] = Field(alias="class")
    remedy: RefusalRemedy
    # Required, but may be null: the record that already covers this refusal.
    covered_by: str | None = Field(max_length=500)

    @property
    def key(self) -> str:
        """One refusal: the same gate refusing the same unit.

        The scope is always the project's configured scope, so it adds
        nothing to the key.
        """

        return hashlib.sha256(
            "\0".join((self.gate, self.unit)).encode("utf-8")
        ).hexdigest()[:32]

    def as_signal(self) -> dict[str, Any]:
        return self.model_dump(mode="json", by_alias=True)


def parse_signal(value: object) -> RecoverableRefusal | None:
    """The signal ``value`` holds, or None unless it parses strictly."""

    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):  # diagnostic-expected: not a signal
            return None
    if not isinstance(value, dict) or value.get("schema") != SIGNAL_SCHEMA:
        return None
    try:
        return RecoverableRefusal.model_validate(value)
    except ValidationError:  # diagnostic-expected: a malformed claim is ignored
        return None


def _marker_lines(text: str) -> Iterable[str]:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(STDERR_MARKER + " "):
            yield stripped[len(STDERR_MARKER) + 1 :].strip()


def extract_signals(tool_result: object) -> list[RecoverableRefusal]:
    """Every signal in one tool result or hook output Core recorded.

    Pass only results Core captured from a tool or hook, never assistant
    text: the caller decides the source, this only parses. A result may be
    the serialized JSON Core stores or its decoded form. Signals are read
    from structured objects carrying the schema and from marker lines in any
    string (a hook's or command's stderr). Duplicates collapse to one.
    """

    root = tool_result
    if isinstance(root, str):
        try:
            root = json.loads(root)
        except (ValueError, RecursionError):  # diagnostic-expected: plain text output
            pass
    found: dict[str, RecoverableRefusal] = {}
    stack: list[tuple[object, int]] = [(root, 0)]
    seen = 0
    while stack and seen < _MAX_WALK_NODES and len(found) < _MAX_SIGNALS_PER_RESULT:
        value, depth = stack.pop()
        seen += 1
        if isinstance(value, dict):
            if value.get("schema") == SIGNAL_SCHEMA:
                signal = parse_signal(value)
                if signal is not None:
                    found.setdefault(
                        json.dumps(signal.as_signal(), sort_keys=True), signal
                    )
                continue
            if depth < _MAX_WALK_DEPTH:
                stack.extend(
                    (item, depth + 1)
                    for key, item in value.items()
                    if key not in _MODEL_WRITTEN_KEYS
                )
        elif isinstance(value, list):
            if depth < _MAX_WALK_DEPTH:
                stack.extend((item, depth + 1) for item in value)
        elif isinstance(value, str) and STDERR_MARKER in value:
            for raw in _marker_lines(value):
                signal = parse_signal(raw)
                if signal is not None:
                    found.setdefault(
                        json.dumps(signal.as_signal(), sort_keys=True), signal
                    )
    return list(found.values())


class RecoverableRefusalSettings(BaseModel):
    """``metadata["recoverable_refusal"]`` on a project.

    Enabling requires both ``scope`` and ``verifier``: a signal is a claim,
    and without a verifier any tool output, including text a model had a
    command print, would be believed. A setting without them is invalid,
    and an invalid setting keeps the feature off.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    # The scope this project's goals belong to: exact ("project:alpha"), or
    # a prefix ending in "*" ("project:*") for a project that hosts many
    # sub-scopes. A signal outside it never counts.
    scope: str | None = Field(default=None, min_length=1, max_length=200)
    # argv template run without a shell. "{signal_json}" (or "{signal}"),
    # "{scope}" (the signal's scope, once it matched), "{scope_setting}" (the
    # raw setting) and "{goal_id}" are replaced in one pass; the signal JSON is
    # also written to stdin. Exit 0 confirms; anything else means the
    # signal does not count. It must check a record the tool wrote itself,
    # including covered_by against that record.
    verifier: list[str] | None = Field(default=None, min_length=1, max_length=32)
    # argv template run without a shell that lists recent refusals the
    # project's own tooling recorded, newest first, for refusals inside
    # commands Core never sees (a harness's own shell). "{scope}" (the
    # setting without a trailing "*"), "{scope_setting}", "{goal_id}" and
    # "{since}" (ISO UTC) are replaced. It prints a JSON array of v1
    # signals on stdout.
    source: list[str] | None = Field(default=None, min_length=1, max_length=32)
    # One command's limit, and every command's limit within one decision.
    verifier_timeout_seconds: float = Field(default=10.0, gt=0, le=60)
    decision_budget_seconds: float = Field(default=30.0, gt=0, le=120)
    # Refuse the agent's own goal block while a recent refusal is unresolved.
    refuse_self_block: bool = True
    # How many of the goal's latest turns the self-block refusal looks at.
    self_block_lookback_turns: int = Field(default=3, ge=1, le=50)
    # The same refusal seen more than this many times without progress
    # blocks the goal as before, naming the gate.
    repeat_limit: int = Field(default=5, ge=1, le=100)
    # How many times in its life a goal may be kept running by refusals.
    # Nothing resets this count; past it the normal block applies.
    max_no_block_decisions: int = Field(default=20, ge=1, le=1_000)

    @model_validator(mode="after")
    def enabled_needs_scope_and_verifier(self) -> "RecoverableRefusalSettings":
        if self.enabled and (self.scope is None or not self.verifier):
            raise ValueError("enabling recoverable refusals needs scope and verifier")
        if self.scope is not None and self.scope.endswith("*"):
            if not self.scope[:-1].strip():
                raise ValueError("a scope prefix needs text before '*'")
        return self

    @property
    def scope_base(self) -> str:
        """The exact scope, or the prefix without its trailing ``*``."""

        scope = self.scope or ""
        return scope[:-1] if scope.endswith("*") else scope

    def scope_matches(self, scope: str) -> bool:
        """Exact match, or for a ``prefix*`` setting, a scope starting with it."""

        if not self.scope:
            return False
        if self.scope.endswith("*"):
            return scope.startswith(self.scope_base)
        return scope == self.scope


DISABLED = RecoverableRefusalSettings()
# A conversation may only make the feature stricter: lower these limits...
_SESSION_LOWER_ONLY = (
    "repeat_limit",
    "self_block_lookback_turns",
    "verifier_timeout_seconds",
    "max_no_block_decisions",
)


def merge_settings(project: object, session: object) -> RecoverableRefusalSettings:
    """The project's settings, made stricter by the conversation's.

    Only the project enables the feature or names its commands. A
    conversation may lower ``repeat_limit``, ``self_block_lookback_turns``,
    ``verifier_timeout_seconds`` and ``max_no_block_decisions`` and turn
    ``refuse_self_block`` off;
    anything else it says is ignored. An invalid project setting means off.
    """

    if not isinstance(project, Mapping) or not project:
        return DISABLED
    try:
        settings = RecoverableRefusalSettings.model_validate(dict(project))
    except ValidationError as exc:
        # diagnostic-expected: an invalid setting keeps today's behaviour.
        record_caught_exception(
            "chat",
            "chat.recoverable_refusal.settings_invalid",
            "Recoverable refusal settings were invalid; the feature stays off.",
            exc,
            stage="chat",
        )
        return DISABLED
    if not isinstance(session, Mapping):
        return settings
    changes: dict[str, Any] = {}
    for key in _SESSION_LOWER_ONLY:
        value = session.get(key)
        current = getattr(settings, key)
        if key == "verifier_timeout_seconds":
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                if 0 < value < current:
                    changes[key] = float(value)
        elif isinstance(value, int) and not isinstance(value, bool):
            if 0 < value < current:
                changes[key] = value
    if session.get("refuse_self_block") is False:
        changes["refuse_self_block"] = False
    if not changes:
        return settings
    try:
        return RecoverableRefusalSettings.model_validate(
            {**settings.model_dump(), **changes}
        )
    except ValidationError:  # diagnostic-expected: an unusable override is ignored
        return settings


async def load_settings(
    store: Any, engagement_id: str | None, session_id: str | None
) -> RecoverableRefusalSettings:
    """The settings for a goal; one project read when the feature is unset."""

    if not engagement_id:
        return DISABLED
    try:
        project = (await store.get(Engagement, engagement_id)).metadata.get(
            SETTINGS_KEY
        )
    except NotFoundError:  # diagnostic-expected: no project, no setting
        return DISABLED
    if not isinstance(project, Mapping) or not project.get("enabled"):
        return DISABLED
    session: object = None
    if session_id:
        try:
            session = (await store.get(ChatSession, session_id)).metadata.get(
                SETTINGS_KEY
            )
        except NotFoundError:  # diagnostic-expected: no conversation, no override
            session = None
    return merge_settings(project, session)


# ---------------------------------------------------------------------------
# Running the project's commands.
# ---------------------------------------------------------------------------

_PLACEHOLDER = re.compile(r"\{(signal_json|signal|scope_setting|scope|goal_id|since)\}")


def fill_template(template: Iterable[str], values: Mapping[str, str]) -> list[str]:
    """Replace placeholders in one pass; values are never expanded again."""

    def one(match: re.Match[str]) -> str:
        name = match.group(1)
        return values[name] if name in values else match.group(0)

    return [_PLACEHOLDER.sub(one, part) for part in template]


class DecisionBudget:
    """The time every command in one decision may take together."""

    def __init__(self, seconds: float) -> None:
        self.deadline = time.monotonic() + seconds

    def remaining(self) -> float:
        return self.deadline - time.monotonic()

    def timeout(self, settings: RecoverableRefusalSettings) -> float | None:
        left = self.remaining()
        return min(settings.verifier_timeout_seconds, left) if left > 0 else None


class _OutputTooLarge(Exception):
    pass


async def _run(
    argv: list[str],
    *,
    stdin: bytes,
    timeout: float,
    max_output: int,
    event_code: str,
    message: str,
) -> tuple[int, bytes, bytes] | None:
    """Run one configured command without a shell; None when it did not finish.

    Output is read as it arrives and the command is killed once stdout
    passes ``max_output`` or the timeout ends. Whatever stops the wait,
    including cancellation of the caller, the child is killed and reaped.
    """

    process: asyncio.subprocess.Process | None = None
    stdout = bytearray()
    stderr = bytearray()

    async def read_stdout() -> None:
        assert process is not None and process.stdout is not None
        while chunk := await process.stdout.read(65_536):
            stdout.extend(chunk)
            if len(stdout) > max_output:
                raise _OutputTooLarge(f"output passed {max_output} bytes")

    async def read_stderr() -> None:
        assert process is not None and process.stderr is not None
        while chunk := await process.stderr.read(65_536):
            if len(stderr) < _VERIFIER_OUTPUT_BYTES:
                stderr.extend(chunk[: _VERIFIER_OUTPUT_BYTES - len(stderr)])

    async def drive() -> int:
        assert process is not None and process.stdin is not None
        try:
            process.stdin.write(stdin)
            await process.stdin.drain()
        except (
            BrokenPipeError,
            ConnectionResetError,
        ):  # diagnostic-expected: it ignores stdin
            pass
        finally:
            process.stdin.close()
        await asyncio.gather(read_stdout(), read_stderr())
        return await process.wait()

    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={
                key: value
                for key, value in os.environ.items()
                if key in {"PATH", "HOME", "LANG"}
            },
        )
        returncode = await asyncio.wait_for(drive(), timeout=timeout)
    except (OSError, ValueError, TimeoutError, _OutputTooLarge) as exc:
        record_caught_exception("chat", event_code, message, exc, stage="chat")
        return None
    finally:
        if process is not None and process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:  # diagnostic-expected: it already exited
                pass
            await asyncio.shield(process.wait())
    return returncode, bytes(stdout), bytes(stderr)


Verdict = Literal["pass", "reject", "error"]


async def verify_signal(
    settings: RecoverableRefusalSettings,
    signal: RecoverableRefusal,
    *,
    goal_id: str,
    budget: DecisionBudget,
) -> Verdict:
    """Whether the signal counts now.

    ``pass``: its scope matches the project's setting (exactly, or under a
    ``prefix*``) and the verifier exited 0.
    ``reject``: another scope, or the verifier exited non-zero; the signal
    does not count, and nothing already recorded changes. ``error``: no verifier, no time left in the
    decision, or the verifier did not finish; it counts for nothing either
    way. Nothing is cached: every decision verifies again.
    """

    if settings.scope is None or not settings.scope_matches(signal.scope):
        record_diagnostic(
            "info",
            "chat",
            "chat.recoverable_refusal.scope_mismatch",
            "A recoverable refusal named another scope; it does not count.",
            outcome="fallback",
            stage="chat",
            metadata={"gate": signal.gate[:200]},
        )
        return "reject"
    timeout = budget.timeout(settings)
    if not settings.verifier or timeout is None:
        return "error"
    payload = json.dumps(signal.as_signal(), sort_keys=True, ensure_ascii=False)
    argv = fill_template(
        settings.verifier,
        {
            "signal_json": payload,
            "signal": payload,
            # The signal's own scope, now that it matched the setting.
            "scope": signal.scope,
            "scope_setting": settings.scope,
            "goal_id": goal_id,
        },
    )
    ran = await _run(
        argv,
        stdin=payload.encode("utf-8"),
        timeout=timeout,
        max_output=_VERIFIER_OUTPUT_BYTES,
        event_code="chat.recoverable_refusal.verifier_failed",
        message="The recoverable refusal verifier did not finish; the signal does not count.",
    )
    if ran is None:
        return "error"
    returncode, _stdout, stderr = ran
    if returncode != 0:
        record_diagnostic(
            "info",
            "chat",
            "chat.recoverable_refusal.verifier_rejected",
            "The recoverable refusal verifier did not confirm the signal.",
            outcome="fallback",
            stage="chat",
            metadata={
                "gate": signal.gate[:200],
                "exit_code": returncode,
                "stderr": stderr.decode("utf-8", "ignore")[:500],
            },
        )
        return "reject"
    return "pass"


async def _first_verified(
    settings: RecoverableRefusalSettings,
    signals: list[RecoverableRefusal],
    *,
    goal_id: str,
    budget: DecisionBudget,
) -> RecoverableRefusal | None:
    """The first signal that passes, newest first, at most ten tried."""

    for signal in signals[:_MAX_VERIFIED_PER_DECISION]:
        verdict = await verify_signal(settings, signal, goal_id=goal_id, budget=budget)
        if verdict == "pass":
            return signal
        if budget.remaining() <= 0:
            break
    return None


async def pull_signals(
    settings: RecoverableRefusalSettings,
    *,
    goal_id: str,
    since: datetime,
    budget: DecisionBudget,
) -> list[RecoverableRefusal] | None:
    """The signals the project's ``source`` lists for this goal now.

    Strictly parsed and limited to the configured scope (or prefix), in the source's
    order (newest first). None when the source is missing, failed, timed
    out, wrote more than the output cap, or did not print a JSON array: then
    Core learns nothing, not even that a refusal went away.
    """

    timeout = budget.timeout(settings)
    if not settings.enabled or not settings.source or timeout is None:
        return None
    stamp = since.astimezone(UTC).isoformat().replace("+00:00", "Z")
    ran = await _run(
        fill_template(
            settings.source,
            {
                "scope": settings.scope_base,
                "scope_setting": settings.scope or "",
                "goal_id": goal_id,
                "since": stamp,
            },
        ),
        stdin=b"",
        timeout=timeout,
        max_output=_SOURCE_OUTPUT_BYTES,
        event_code="chat.recoverable_refusal.source_failed",
        message="The recoverable refusal source did not finish; nothing was pulled.",
    )
    if ran is None or ran[0] != 0:
        return None
    try:
        listed = json.loads(ran[1])
    except (
        ValueError,
        RecursionError,
    ):  # diagnostic-expected: unreadable output pulls nothing
        return None
    if not isinstance(listed, list):
        return None
    pulled: list[RecoverableRefusal] = []
    for item in listed[:_MAX_PULLED_SIGNALS]:
        signal = parse_signal(item) if isinstance(item, dict) else None
        if signal is not None and settings.scope_matches(signal.scope):
            pulled.append(signal)
    return pulled


def remedy_text(signal: Mapping[str, Any] | RecoverableRefusal) -> str:
    """What Core tells the agent: open the remedy, continue, do not block."""

    data = signal.as_signal() if isinstance(signal, RecoverableRefusal) else signal
    raw = data.get("remedy")
    remedy: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
    return (
        f"Core: the refusal by gate `{data.get('gate')}` for `{data.get('unit')}` "
        f"is recoverable. Open the remedy: {remedy.get('open')}; then continue "
        f"with {remedy.get('continue')}. Do not block the goal."
    )


# ---------------------------------------------------------------------------
# What Core records on the goal. An entry stands for one gate refusing one
# unit; it lives until real progress removes it, which resets its count.
# ---------------------------------------------------------------------------


def _goal_state(goal: ChatGoal) -> dict[str, Any]:
    state = goal.metadata.get(GOAL_STATE_KEY)
    return dict(state) if isinstance(state, Mapping) else {}


def _entries(goal: ChatGoal) -> dict[str, dict[str, Any]]:
    entries = _goal_state(goal).get("entries")
    if not isinstance(entries, Mapping):
        return {}
    return {
        str(key): dict(entry)
        for key, entry in entries.items()
        if isinstance(entry, Mapping)
    }


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:  # diagnostic-expected: an unreadable time is no time
        return None


@dataclass(frozen=True)
class RefusalDecision:
    """How Core treats a stop that an unresolved refusal may explain."""

    action: Literal["continue", "block"]
    entry: dict[str, Any]
    reason: str | None = None

    @property
    def gate(self) -> str:
        return str(self.entry.get("signal", {}).get("gate", ""))

    @property
    def remedy(self) -> str:
        return remedy_text(self.entry.get("signal", {}))

    @property
    def block_reason(self) -> str:
        return self.reason or NOT_ACTED_ON_PREFIX + self.gate


def _action(
    entry: Mapping[str, Any], settings: RecoverableRefusalSettings
) -> Literal["continue", "block"]:
    repeats = entry.get("repeats")
    return (
        "block"
        if isinstance(repeats, int) and repeats > settings.repeat_limit
        else "continue"
    )


def decide(
    goal: ChatGoal,
    settings: RecoverableRefusalSettings,
    *,
    turn_ids: Iterable[str],
) -> RefusalDecision | None:
    """The newest captured refusal seen in any of ``turn_ids``, if any.

    ``continue`` keeps the goal running with the remedy; ``block`` means the
    refusal repeated more than the limit and the normal block applies.
    Pulled refusals are not read here: the source is asked again, and
    counted again, at each decision.
    """

    if not settings.enabled:
        return None
    wanted = set(turn_ids)
    candidates = [
        entry
        for entry in _entries(goal).values()
        if entry.get("origin") != "source"
        and wanted.intersection(entry.get("turn_ids") or ())
    ]
    if not candidates:
        return None
    entry = max(candidates, key=lambda item: str(item.get("last_seen_at", "")))
    return RefusalDecision(_action(entry, settings), entry)


def counted_signal_keys(result: object) -> set[str]:
    """Keys of signals Core counted for one tool result (its notice)."""

    decoded = result
    if isinstance(decoded, str):
        try:
            decoded = json.loads(decoded)
        except ValueError:  # diagnostic-expected: plain text carries no notice
            return set()
    if not isinstance(decoded, Mapping):
        return set()
    notice = decoded.get(RESULT_NOTICE_KEY)
    if not isinstance(notice, Mapping) or notice.get("continue") is not True:
        return set()
    keys = notice.get("keys")
    return {str(key) for key in keys} if isinstance(keys, list) else set()


@dataclass
class CaptureOutcome:
    """What one captured tool result changed."""

    # Verified signals still under the repeat limit: the goal continues.
    honoured: list[RecoverableRefusal]
    # Verified signals over the limit: they no longer keep the goal running.
    exhausted: list[RecoverableRefusal]
    # The goal entries after the capture, by signal key.
    entries: dict[str, dict[str, Any]]
    # What the caller stores on the turn's tool step.
    recorded: list[dict[str, Any]] | None = None
    # Every signal had been counted for this same tool call before.
    already_counted: bool = False

    @property
    def notice(self) -> dict[str, Any] | None:
        if not self.honoured:
            return None
        return {
            "continue": True,
            "keys": [signal.key for signal in self.honoured],
            "instruction": " ".join(remedy_text(item) for item in self.honoured),
        }


async def capture(
    store: Any,
    turn: ChatTurn,
    tool_result: object,
    *,
    tool_call_id: str | None = None,
) -> CaptureOutcome | None:
    """Record the signals in one tool result Core captured for a goal turn.

    A verified signal with ``covered_by`` set reports its remedy applied:
    it is the only progress that clears that gate and unit and resets its
    count. A verified signal without it is counted. A rejected, unverifiable
    or absent signal changes nothing: it only does not count. A capture that
    keeps the goal running spends one of its lifetime no-block decisions. Returns None when the feature is off or the
    turn has no goal. The goal is updated here; the turn is not, because its
    running loop owns the turn's revision: the caller stores ``recorded`` on
    the tool step it saves. With ``tool_call_id``, a result read again (two
    wakes of one wait, or a restart before its step was saved) counts once.
    """

    if not turn.goal_id:
        return None
    signals = extract_signals(tool_result)
    if not signals:
        return None
    settings = await load_settings(store, turn.engagement_id, turn.session_id)
    if not settings.enabled:
        return None
    budget = DecisionBudget(settings.decision_budget_seconds)
    verified: list[RecoverableRefusal] = []
    covered: list[RecoverableRefusal] = []
    for signal in signals[:_MAX_VERIFIED_PER_DECISION]:
        verdict = await verify_signal(
            settings, signal, goal_id=turn.goal_id, budget=budget
        )
        if verdict == "pass":
            (covered if signal.covered_by else verified).append(signal)
    await _resolve(store, turn.goal_id, covered)
    if not verified:
        return None
    outcome = await _record(
        store,
        turn.goal_id,
        turn.id,
        verified,
        settings,
        origin="capture",
        tool_call_id=tool_call_id,
    )
    if (
        outcome is not None
        and outcome.honoured
        and not outcome.already_counted
        and not await claim_no_block(store, turn.goal_id, settings)
    ):
        outcome.exhausted.extend(outcome.honoured)
        outcome.honoured.clear()
    return outcome


async def _resolve(
    store: Any,
    goal_id: str,
    covered: Iterable[RecoverableRefusal],
) -> None:
    """Real progress: a verified ``covered_by`` clears its gate and unit.

    This is the only way an entry is removed and its count reset. The
    verifier must check ``covered_by`` against the tool's own record.
    """

    gone = {signal.key for signal in covered if signal.covered_by}
    if not gone:
        return

    def plan(goal: ChatGoal) -> dict[str, Any] | None:
        entries = _entries(goal)
        kept = {key: entry for key, entry in entries.items() if key not in gone}
        if len(kept) == len(entries):
            return None
        state = _goal_state(goal)
        return {
            "metadata": {
                **goal.metadata,
                GOAL_STATE_KEY: {
                    **state,
                    "entries": kept,
                    "last_resolution": {
                        "at": utc_now().isoformat(),
                        "reason": "covered",
                        "keys": sorted(set(entries) - set(kept)),
                    },
                },
            }
        }

    try:
        await revise_latest(store, ChatGoal, goal_id, plan)
    except NotFoundError:  # diagnostic-expected: the goal was removed
        pass


async def _record(
    store: Any,
    goal_id: str,
    turn_id: str,
    verified: list[RecoverableRefusal],
    settings: RecoverableRefusalSettings,
    *,
    origin: Literal["capture", "source"],
    tool_call_id: str | None = None,
) -> CaptureOutcome | None:
    """Count verified signals on the goal and tell the supervisor."""

    stamp = utc_now().isoformat()
    outcome = CaptureOutcome(honoured=[], exhausted=[], entries={})
    first_sightings: list[RecoverableRefusal] = []
    # When each signal was counted: a result read again keeps its first time,
    # so the step it saves is the same one.
    counted_at: dict[str, str] = {}

    def plan(goal: ChatGoal) -> dict[str, Any] | None:
        outcome.honoured.clear()
        outcome.exhausted.clear()
        first_sightings.clear()
        counted_at.clear()
        outcome.already_counted = True
        state = _goal_state(goal)
        entries = _entries(goal)
        for signal in verified:
            previous = entries.get(signal.key) or {}
            calls = dict(previous.get("tool_calls") or {})
            if tool_call_id is not None and tool_call_id in calls:
                counted_at[signal.key] = calls[tool_call_id]
                if int(previous.get("repeats") or 0) > settings.repeat_limit:
                    outcome.exhausted.append(signal)
                else:
                    outcome.honoured.append(signal)
                continue
            outcome.already_counted = False
            if tool_call_id is not None:
                calls[tool_call_id] = stamp
            fresh = not previous
            repeats = 1 if fresh else int(previous.get("repeats") or 0) + 1
            turn_ids = [] if fresh else list(previous.get("turn_ids") or [])
            if turn_id not in turn_ids:
                turn_ids.append(turn_id)
            entries[signal.key] = {
                "signal": signal.as_signal(),
                "first_seen_at": stamp if fresh else previous.get("first_seen_at"),
                "last_seen_at": stamp,
                "repeats": repeats,
                "turn_ids": turn_ids[-_MAX_TURN_IDS:],
                "verified": True,
                "origin": origin,
                "tool_calls": dict(
                    # By time: PostgreSQL does not keep the order of keys.
                    sorted(calls.items(), key=lambda item: item[1])[-_MAX_TURN_IDS:]
                ),
            }
            if fresh:
                first_sightings.append(signal)
            if repeats > settings.repeat_limit:
                outcome.exhausted.append(signal)
            else:
                outcome.honoured.append(signal)
        kept = dict(
            sorted(
                entries.items(),
                key=lambda item: str(item[1].get("last_seen_at", "")),
            )[-_MAX_GOAL_ENTRIES:]
        )
        outcome.entries = kept
        if outcome.already_counted:
            return None
        return {
            "metadata": {
                **goal.metadata,
                GOAL_STATE_KEY: {**state, "entries": kept},
            }
        }

    try:
        goal = await revise_latest(store, ChatGoal, goal_id, plan)
    except NotFoundError:  # diagnostic-expected: the goal was removed
        return None

    outcome.recorded = [
        {
            "key": signal.key,
            "signal": signal.as_signal(),
            "captured_at": counted_at.get(signal.key, stamp),
        }
        for signal in verified
    ]
    for signal in first_sightings:
        await emit_event(
            store,
            goal,
            signal,
            turn_id=turn_id,
            stage="captured" if origin == "capture" else "pulled",
            origin=origin,
        )
    for signal in outcome.exhausted:
        if outcome.already_counted:
            break
        if (
            outcome.entries.get(signal.key, {}).get("repeats")
            == settings.repeat_limit + 1
        ):
            await emit_event(
                store,
                goal,
                signal,
                turn_id=turn_id,
                stage="not_acted_on",
                origin=origin,
            )
    return outcome


async def reset_after_continue(
    store: Any, goal: ChatGoal, decision: RefusalDecision
) -> None:
    """Keep the goal running: clear its stall streak and tell its agent."""

    from .chat_goal_addenda import guidance_change_fields

    def plan(current: ChatGoal) -> dict[str, Any] | None:
        if current.status != ChatGoalStatus.RUNNING:
            return None
        return {
            "consecutive_stalls": 0,
            **guidance_change_fields(current, decision.remedy, author="core"),
        }

    try:
        await revise_latest(store, ChatGoal, goal.id, plan)
    except NotFoundError:  # diagnostic-expected: the goal was removed
        pass


async def emit_event(
    store: Any,
    goal: ChatGoal,
    signal: RecoverableRefusal,
    *,
    turn_id: str | None,
    stage: Literal["captured", "pulled", "not_acted_on", "self_block_refused"],
    origin: str = "capture",
) -> None:
    """Tell the supervisor: a project event it can query and open a case on."""

    from .butler_oversight import (
        ButlerEventPayload,
        ButlerEvidenceRef,
        _append_project_event,
    )

    refs = [ButlerEvidenceRef(kind="goal", id=goal.id, project_id=goal.engagement_id)]
    if turn_id:
        refs.append(
            ButlerEvidenceRef(
                kind="chat_turn", id=turn_id, project_id=goal.engagement_id
            )
        )
    payload = ButlerEventPayload(
        project_id=goal.engagement_id,
        goal_id=goal.id,
        session_id=goal.session_id,
        source="core",
        actor_role="core",
        summary=(
            f"A tool reported a recoverable refusal ({stage}); Core kept the goal "
            "running. Open the remedy on the goal's behalf if its agent does not."
        )[:500],
        metrics={
            "stage": stage,
            # "capture": Core recorded it in a tool result or hook output;
            # "source": Core pulled it from the project's refusal source.
            "origin": origin,
            "gate": signal.gate[:200],
            "scope": signal.scope[:200],
            "unit": signal.unit[:200],
            "remedy_kind": signal.remedy.kind[:200],
            "remedy_open": signal.remedy.open[:200],
            "remedy_continue": signal.remedy.continue_[:200],
            "covered_by": signal.covered_by[:200] if signal.covered_by else None,
        },
        verification_state="core_observed",
        evidence_refs=refs,
    )
    try:
        async with store.transaction(immediate=True) as transaction:
            await _append_project_event(
                transaction,
                engagement_id=goal.engagement_id,
                event_type=EVENT_TYPE,
                payload=payload,
                idempotency_key=(
                    f"recoverable-refusal:{goal.id}:{signal.key}:{stage}:"
                    f"{origin}:{turn_id or ''}:"
                    f"{utc_now().isoformat() if origin == 'source' else ''}"
                ),
                now=utc_now(),
            )
    except Exception as exc:  # diagnostic-expected: the goal runs on without it
        record_caught_exception(
            "chat",
            "chat.recoverable_refusal.event_failed",
            "Core could not record a recoverable refusal event.",
            exc,
            stage="chat",
        )


async def claim_no_block(
    store: Any, goal_id: str, settings: RecoverableRefusalSettings
) -> bool:
    """Spend one of the goal's lifetime no-block decisions, if one is left.

    The count lives on the goal and nothing resets it, not a resume, not a
    covered refusal. False means the normal block applies.
    """

    claimed: list[bool] = []

    def plan(goal: ChatGoal) -> dict[str, Any] | None:
        claimed.clear()
        state = _goal_state(goal)
        used = state.get("no_block_decisions")
        used = used if isinstance(used, int) and used >= 0 else 0
        if used >= settings.max_no_block_decisions:
            claimed.append(False)
            return None
        claimed.append(True)
        return {
            "metadata": {
                **goal.metadata,
                GOAL_STATE_KEY: {**state, "no_block_decisions": used + 1},
            }
        }

    try:
        await revise_latest(store, ChatGoal, goal_id, plan)
    except NotFoundError:  # diagnostic-expected: the goal was removed
        return False
    return bool(claimed and claimed[0])


async def _spend(
    store: Any,
    goal: ChatGoal,
    settings: RecoverableRefusalSettings,
    decision: RefusalDecision | None,
) -> RefusalDecision | None:
    """A ``continue`` decision costs one lifetime no-block decision."""

    if decision is None or decision.action != "continue":
        return decision
    if await claim_no_block(store, goal.id, settings):
        return decision
    return RefusalDecision("block", decision.entry, reason=BUDGET_EXHAUSTED_REASON)


async def current_decision(
    store: Any,
    goal: ChatGoal,
    *,
    turn_ids: Iterable[str],
    settings: RecoverableRefusalSettings | None = None,
    since: datetime | None = None,
) -> RefusalDecision | None:
    """Whether a refusal keeps the goal running, decided and verified now.

    A captured refusal on one of ``turn_ids`` is verified again: a pass
    decides; a rejection or error only means it does not count now, and
    never clears or resets it. Without a passing captured refusal and
    with ``since`` given, the project's ``source`` is asked (see
    ``pulled_decision``); the first of ``turn_ids`` is the turn a pulled
    signal is counted on. All of it shares one decision budget, and any
    failure means no decision, so Core behaves as it would without it. A
    ``continue`` spends one of the goal's lifetime no-block decisions; with
    none left the decision is a block.
    """

    if settings is None:
        settings = await load_settings(store, goal.engagement_id, goal.session_id)
    if not settings.enabled:
        return None
    budget = DecisionBudget(settings.decision_budget_seconds)
    turn_ids = list(turn_ids)
    try:
        decision = decide(goal, settings, turn_ids=turn_ids)
        if decision is not None:
            signal = parse_signal(decision.entry.get("signal"))
            verdict: Verdict = (
                await verify_signal(settings, signal, goal_id=goal.id, budget=budget)
                if signal is not None
                else "reject"
            )
            if verdict == "pass":
                return await _spend(store, goal, settings, decision)
        if since is None or not turn_ids:
            return None
        pulled = await pulled_decision(
            store, goal, settings, turn_id=turn_ids[0], since=since, budget=budget
        )
        return await _spend(store, goal, settings, pulled)
    except Exception as exc:  # diagnostic-expected: the usual decision applies
        record_caught_exception(
            "chat",
            "chat.recoverable_refusal.decision_failed",
            "Core could not decide on a recoverable refusal.",
            exc,
            stage="chat",
        )
        return None


async def pulled_decision(
    store: Any,
    goal: ChatGoal,
    settings: RecoverableRefusalSettings,
    *,
    turn_id: str,
    since: datetime,
    budget: DecisionBudget | None = None,
) -> RefusalDecision | None:
    """Ask the project's ``source`` when no captured signal applies.

    One verified signal is enough. It is counted on the goal like a captured
    one (keyed by gate and unit in the configured scope), so repeated pulls
    reach the repeat limit and the normal block. A refusal the source stops
    listing, or that the verifier rejects, is not progress and is never
    cleared; only a verified listed signal with ``covered_by`` set clears its
    gate and unit. The caller spends the lifetime no-block decision.
    """

    if budget is None:
        budget = DecisionBudget(settings.decision_budget_seconds)
    pulled = await pull_signals(settings, goal_id=goal.id, since=since, budget=budget)
    if pulled is None:
        return None
    covered: list[RecoverableRefusal] = []
    for signal in [item for item in pulled if item.covered_by][
        :_MAX_VERIFIED_PER_DECISION
    ]:
        if (
            await verify_signal(settings, signal, goal_id=goal.id, budget=budget)
            == "pass"
        ):
            covered.append(signal)
    await _resolve(store, goal.id, covered)
    candidates = [signal for signal in pulled if not signal.covered_by]
    passed = await _first_verified(settings, candidates, goal_id=goal.id, budget=budget)
    if passed is None:
        return None
    outcome = await _record(
        store, goal.id, turn_id, [passed], settings, origin="source"
    )
    if outcome is None:
        return None
    entry = outcome.entries.get(passed.key)
    if entry is None:
        return None
    return RefusalDecision(_action(entry, settings), dict(entry))


async def self_block_refusal(store: Any, goal: ChatGoal) -> str | None:
    """Why the goal's own block is refused, or None to let it block.

    Refused while one of the goal's latest turns carries a verified,
    unresolved refusal under the repeat limit and the project keeps
    ``refuse_self_block`` on. The message gives the agent the remedy. Only
    the agent's own ``goal.block`` comes here: a block that waits on an
    operator action is never refused.
    """

    settings = await load_settings(store, goal.engagement_id, goal.session_id)
    if not settings.enabled or not settings.refuse_self_block:
        return None
    turns = await store.find_entities(
        ChatTurn,
        {"goal_id": goal.id},
        session_id=goal.session_id,
        limit=settings.self_block_lookback_turns,
        newest_first=True,
    )
    decision = await current_decision(
        store,
        goal,
        turn_ids=[turn.id for turn in turns],
        settings=settings,
        since=min((turn.created_at for turn in turns), default=None),
    )
    if decision is None or decision.action != "continue":
        return None
    signal = parse_signal(decision.entry.get("signal"))
    if signal is not None:
        await emit_event(
            store,
            goal,
            signal,
            turn_id=turns[0].id if turns else None,
            stage="self_block_refused",
            origin=str(decision.entry.get("origin") or "capture"),
        )
    return (
        "Core refused to block this goal: a tool reported that its refusal is "
        "recoverable. " + decision.remedy
    )


async def recently_active(store: Any, goal: ChatGoal, *, since: datetime) -> bool:
    """Whether the goal saw a refusal since then that still keeps it running.

    The feature must be on, the refusal not yet past the repeat limit (past
    it, the goal blocks as before), and last seen at or after ``since``.
    """

    entries = _entries(goal)
    if not entries:
        return False
    settings = await load_settings(store, goal.engagement_id, goal.session_id)
    if not settings.enabled:
        return False
    for entry in entries.values():
        seen = _parse_time(entry.get("last_seen_at"))
        if (
            _action(entry, settings) == "continue"
            and seen is not None
            and seen >= since
        ):
            return True
    return False
