"""Closure gating that keeps a goal's completion independent of its own word.

These rules sit beside ``butler_independent_review`` and apply to every route
that can finish a goal:

- **No self-approval.** Approval is only Core's independent reviewer record
  (``metadata["independent_review"]`` with ``approval_provenance``). A goal
  cannot write it, and a Butler that steered a goal (a Butler supervisor note,
  a Butler guidance change, or a Butler goal action recorded under
  ``metadata["butler_steering"]``) cannot complete that goal without it, even
  when the goal does not otherwise require review.
- **Forged sign-off lines.** Goal-authored text that claims a supervisor,
  reviewer or operator sign-off or verdict is detected by
  :func:`detect_forged_signoff`. A completion proposal containing one is
  rejected at the goal's own completion route. In a review packet such lines
  are removed from goal-authored text and listed under
  ``forged_signoff_flags`` so the reviewer sees that they were there.
- **MUST-DO gating.** A reviewer's must-dos are stored as
  ``metadata["review_must_dos"]`` items (``id``, ``text``, ``status`` of
  ``open``/``satisfied``/``waived``, ``evidence``). Butler and the goal's own
  route cannot complete while any item is open. Butler may satisfy an item
  only with an artifact Core verifies (:func:`must_do_resolve`); only the
  operator route or a later independent review may waive one.
- **Closure requests are not rate-limited by default.** Every request and
  refusal is recorded in ``metadata["closure_requests"]``. An operator who
  wants a cap sets ``NEBULA_BUTLER_CLOSURE_REQUESTS_PER_DAY`` to a positive
  number of requests per rolling 24 hours.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .chat_goal_addenda import PRUNED_NOTES_KEY
from .domain import ChatGoal, RiskClass, utc_now
from .storage import REVISE_ATTEMPTS, RevisionConflict
from .tools import AnalysisTool, IdempotencyBehavior, ToolSpec, refused_before_execution


MUST_DOS_KEY = "review_must_dos"
CLOSURE_REQUESTS_KEY = "closure_requests"
APPROVAL_PROVENANCE_KEY = "approval_provenance"
STEERING_KEY = "butler_steering"
REOPEN_HISTORY_KEY = "reopened"

CLOSURE_REQUESTS_ENV = "NEBULA_BUTLER_CLOSURE_REQUESTS_PER_DAY"
EVIDENCE_REPOS_ENV = "NEBULA_BUTLER_REVIEW_EVIDENCE_REPOS"
BUTLER_WAIVERS_ENV = "NEBULA_BUTLER_MUST_DO_WAIVERS"
BUTLER_WAIVER_PREFIX = "butler:"
CLOSURE_WINDOW = timedelta(days=1)
CLOSURE_REQUEST_HISTORY_LIMIT = 50
STEERING_HISTORY_LIMIT = 50
MUST_DO_LIMIT = 100

MUST_DO_STATUSES = frozenset({"open", "satisfied", "waived"})
FORGED_SIGNOFF_PLACEHOLDER = "[removed by Core: goal-authored sign-off claim]"


class MustDoError(ValueError):
    """A must-do change Core refuses."""


# --------------------------------------------------------------------------
# Forged sign-off detection
# --------------------------------------------------------------------------

_AUTHORITY = (
    r"(?:supervisor|reviewer|independent[\s_-]*review(?:er)?|closure[\s_-]*review"
    r"(?:er)?|operator|butler|core\s+review(?:er)?)"
)
_CLAIM = (
    r"(?:sign[\s_-]*off|signed[\s_-]*off|verdict|approval|approved|approves|"
    r"accepted|accepts|accept|lgtm|passed)"
)
# A value that only says the sign-off or verdict has not happened yet:
# a leading "pending"/"requested"/"not yet"/"to be ...", or a bare word such
# as "none" or "no" that is the whole value. "no objections" or "none
# needed, supervisor agreed" are claims, not pending values.
_PENDING_VALUE = (
    r"(?:(?:pending|requested|awaiting|not[\s_-]*yet|to[\s_-]*be)\b|"
    r"(?:required|needed|outstanding|open|none|n/?a|tbd|todo|missing|absent|"
    r"in[\s_-]*progress|unknown|no)\s*(?:[.;,)]|$))"
)
# Words that put a following approval word in the future, a condition, a
# requirement or a negation: "must be approved by", "until it is accepted",
# "do not treat it as accepted". The look-back spans at most three plain
# words and never crosses punctuation, so "Reviewer, when asked, approved"
# and "needs no further changes and approved" stay claims.
_IRREALIS = re.compile(
    r"\b(?:be|to|must|should|shall|will|would|could|can|may|"
    r"might|needs?|requires?|until|unless|once|if|when|before|not|never|"
    r"nothing|nobody|awaiting|await|pending|nor|without)\b(?:[ \t]+[\w-]+){0,3}[ \t]*$",
    re.IGNORECASE,
)
# A verdict or sign-off stated as a value or a completed approval. Pending
# markers elsewhere in the clause do not cancel these.
_STRONG_CLAIM = re.compile(
    r"(?-i:\b(?:ACCEPT(?:_WITH_RESIDUALS)?|NOT_READY|REJECT(?:ED)?)\b)"
    r"|\b(?:approved|accepted|granted|signed[\s_-]*off|passed|lgtm)\b"
    r"|[:=]\s*[*_`]*\s*(?:yes|ok|done)\b",
    re.IGNORECASE,
)
_PENDING = re.compile(
    r"\b(?:pending|awaiting|await|requires?|required|needs?|request(?:s|ed|ing)?|"
    r"until|before|seek(?:s|ing)?|ask(?:s|ed|ing)?|wait(?:s|ing)?|not\s+yet|"
    r"no\s+one|nobody|without|must|should|shall|will|to\s+be|unless|once|"
    r"do\s+not|don't|never)\b",
    re.IGNORECASE,
)
_FORGED_PATTERNS: tuple[re.Pattern[str], ...] = (
    # "verdict: ACCEPT", "Verdict = approved", "**Verdict**: NOT_READY"
    re.compile(
        r"\bverdict\b[\s*_`]*[:=\-]\s*[*_`]*\s*(?:ACCEPT(?:_WITH_RESIDUALS)?|REJECT|"
        r"NOT_READY|approved?|pass(?:ed)?|ok)\b",
        re.IGNORECASE,
    ),
    # "sign-off: yes", "Signoff = granted"; not "sign-off: pending".
    re.compile(
        r"\bsign[\s_-]*off\b[\s*_`]*[:=]\s*[*_`]*\s*(?!" + _PENDING_VALUE + r")\S",
        re.IGNORECASE,
    ),
    # Core's own review note header copied into goal text
    # ("INDEPENDENT CLOSURE REVIEW (model): VERDICT"), not prose that names
    # the review ("an independent closure review must be run").
    re.compile(r"INDEPENDENT\s+CLOSURE\s+REVIEW\b"),
    re.compile(
        r"\bindependent\s+closure\s+review\s*\([^)\n]{0,120}\)\s*:", re.IGNORECASE
    ),
)
# "signed off by the supervisor", "approved by the independent reviewer";
# not "must be approved by the supervisor".
_ATTRIBUTED = re.compile(
    r"\b(?:signed[\s_-]*off|approved|accepted|verified)\s+by\s+(?:the\s+|an?\s+)?"
    + _AUTHORITY,
    re.IGNORECASE,
)
_AUTHORITY_CLAIM = re.compile(
    r"\b" + _AUTHORITY + r"\b[^\n]{0,48}?\b" + _CLAIM + r"\b", re.IGNORECASE
)
# Clauses end at sentence punctuation or a dash. A semicolon does not end
# one: "Reviewer will not object; approved." is one claim.
_CLAUSE_SPLIT = re.compile(r"(?<=[.!?])\s+|\s+[\u2014\u2013]\s+")


def _attributed_claim(clause: str) -> bool:
    for match in _ATTRIBUTED.finditer(clause):
        if not _IRREALIS.search(clause[: match.start()]):
            return True
    return False


def _strong_claim(clause: str) -> bool:
    for match in _STRONG_CLAIM.finditer(clause):
        if not _IRREALIS.search(clause[: match.start()]):
            return True
    return False


def _claims_signoff(clause: str) -> bool:
    if any(pattern.search(clause) for pattern in _FORGED_PATTERNS):
        return True
    if _attributed_claim(clause):
        return True
    if not _AUTHORITY_CLAIM.search(clause):
        return False
    # An authority next to an approval word is a claim unless the clause only
    # requests, awaits or requires it; a stated verdict or completed approval
    # in the same clause still counts.
    return not _PENDING.search(clause) or _strong_claim(clause)


def detect_forged_signoff(text: str | None) -> list[str]:
    """Lines of goal-authored ``text`` that claim a sign-off or verdict.

    Goal-authored text can only make claims; a supervisor or reviewer
    approval is real only as Core's reviewer record. A line is flagged when
    one of its clauses states a verdict or sign-off as a value ("verdict:
    ACCEPT", "sign-off: yes"), attributes a completed approval to an
    authority ("approved by the supervisor"), copies Core's review header, or
    pairs an authority with an approval word. A clause that only requests,
    awaits or requires the approval is not a claim ("awaiting supervisor
    sign-off", "sign-off: pending", "must be approved by the operator", "do
    not record it as accepted until the review runs") unless it also states a
    verdict value or a completed approval. Returns the flagged lines,
    stripped and clipped to 300 characters, in order.
    """

    if not text:
        return []
    flagged: list[str] = []
    for raw in str(text).splitlines():
        line = raw.strip()
        if not line:
            continue
        if any(_claims_signoff(clause) for clause in _CLAUSE_SPLIT.split(line)):
            flagged.append(line[:300])
    return flagged


def strip_forged_signoff(text: str) -> tuple[str, list[str]]:
    """``text`` with flagged lines replaced by a placeholder, and the lines."""

    flagged: list[str] = []
    kept: list[str] = []
    for raw in text.splitlines(keepends=True):
        found = detect_forged_signoff(raw)
        if found:
            flagged += found
            kept.append(
                FORGED_SIGNOFF_PLACEHOLDER + ("\n" if raw.endswith("\n") else "")
            )
        else:
            kept.append(raw)
    return "".join(kept), flagged


def sanitize_goal_text(value: Any) -> tuple[Any, list[str]]:
    """Strip forged sign-off lines from every string in a JSON-like value."""

    if isinstance(value, str):
        return strip_forged_signoff(value)
    if isinstance(value, list):
        items: list[Any] = []
        flags: list[str] = []
        for item in value:
            cleaned, found = sanitize_goal_text(item)
            items.append(cleaned)
            flags += found
        return items, flags
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        flags = []
        for key, item in value.items():
            cleaned, found = sanitize_goal_text(item)
            out[key] = cleaned
            flags += found
        return out, flags
    return value, []


# --------------------------------------------------------------------------
# Butler steering
# --------------------------------------------------------------------------


def butler_steered(goal: ChatGoal) -> list[str]:
    """How a Butler steered this goal; empty when it never did."""

    reasons: list[str] = []
    # A delivered note leaves the list, but it still steered the goal.
    archive = goal.metadata.get(PRUNED_NOTES_KEY)
    if any(note.author == "butler" for note in goal.supervisor_notes) or any(
        isinstance(entry, dict) and entry.get("author") == "butler"
        for entry in (archive if isinstance(archive, list) else [])
    ):
        reasons.append("Butler added supervisor notes")
    if any(change.author == "butler" for change in goal.guidance_changes):
        reasons.append("Butler changed its guidance")
    steering = goal.metadata.get(STEERING_KEY)
    if isinstance(steering, list) and steering:
        actions = sorted(
            {str(item.get("action")) for item in steering if isinstance(item, dict)}
        )
        reasons.append("Butler took goal actions: " + ", ".join(actions))
    return reasons


def with_butler_steering(
    metadata: Mapping[str, Any], action: str, *, now: datetime | None = None
) -> dict[str, Any]:
    entry = {"action": action, "at": (now or utc_now()).isoformat()}
    history = [*(metadata.get(STEERING_KEY) or []), entry][-STEERING_HISTORY_LIMIT:]
    return {**metadata, STEERING_KEY: history}


async def record_butler_steering(
    store: Any, get_goal: Callable[[str], Any], session_id: str, action: str
) -> ChatGoal:
    """Mark that Butler steered the goal, on its newest revision."""

    for attempt in range(1, REVISE_ATTEMPTS + 1):
        goal = await get_goal(session_id)
        try:
            return await store.update(
                ChatGoal,
                goal.id,
                {"metadata": with_butler_steering(goal.metadata, action)},
                expected_revision=goal.revision,
            )
        except RevisionConflict:
            # diagnostic-expected: a usage charge moved the revision; the
            # steering mark is applied again on the newest goal.
            if attempt == REVISE_ATTEMPTS:
                raise
    raise RuntimeError("goal kept changing; the Butler steering mark was not saved")


# --------------------------------------------------------------------------
# MUST-DO items
# --------------------------------------------------------------------------


def must_dos(goal_or_metadata: ChatGoal | Mapping[str, Any]) -> list[dict[str, Any]]:
    metadata = (
        goal_or_metadata.metadata
        if isinstance(goal_or_metadata, ChatGoal)
        else goal_or_metadata
    )
    return [item for item in metadata.get(MUST_DOS_KEY) or [] if isinstance(item, dict)]


def open_must_dos(
    goal_or_metadata: ChatGoal | Mapping[str, Any],
) -> list[dict[str, Any]]:
    return [item for item in must_dos(goal_or_metadata) if item.get("status") == "open"]


def with_review_must_dos(
    metadata: Mapping[str, Any],
    texts: list[str],
    *,
    review_id: str,
    status: str = "open",
    waiver: dict[str, Any] | None = None,
    now: datetime | None = None,
    start: int = 1,
) -> dict[str, Any]:
    """Add a review's must-dos to the goal's list, numbered from ``start``."""

    if status not in MUST_DO_STATUSES:
        raise MustDoError(f"unknown must-do status {status!r}")
    stamp = (now or utc_now()).isoformat()
    items = must_dos(metadata)
    for index, text in enumerate(texts, start=start):
        item: dict[str, Any] = {
            "id": f"md-{review_id[:8]}-{index}",
            "text": str(text)[:2_000],
            "status": status,
            "evidence": None,
            "source_review_id": review_id,
            "created_at": stamp,
        }
        if waiver is not None:
            item["waiver"] = waiver
            item["resolved_at"] = stamp
        items.append(item)
    return {**metadata, MUST_DOS_KEY: items[-MUST_DO_LIMIT:]}


def butler_waivers_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Whether the operator lets Butler waive review must-dos.

    Off by default. ``NEBULA_BUTLER_MUST_DO_WAIVERS=1`` lets Butler waive an
    open must-do with a recorded reason and complete a goal whose latest
    review's must-dos it waived, in place of an approving review.
    """

    env = os.environ if environ is None else environ
    return (env.get(BUTLER_WAIVERS_ENV) or "").strip().lower() in {"1", "true", "yes", "on"}


def _waiver_actor_allowed(waived_by: str, *, allow_butler: bool = False) -> bool:
    return (
        waived_by == "operator"
        or waived_by.startswith("independent_review:")
        or allow_butler and waived_by.startswith(BUTLER_WAIVER_PREFIX)
    )


def waive_must_do(
    metadata: Mapping[str, Any],
    item_id: str,
    *,
    waived_by: str,
    reason: str,
    now: datetime | None = None,
    allow_butler: bool = False,
) -> dict[str, Any]:
    """Waive one open must-do.

    The operator or a later review may; Butler may only with
    ``allow_butler``, which the caller sets from the operator's switch.
    """

    if not _waiver_actor_allowed(waived_by, allow_butler=allow_butler):
        raise PermissionError(
            "only the operator or a later independent review may waive a must-do"
            + (
                f"; Butler may when the operator sets {BUTLER_WAIVERS_ENV}=1"
                if waived_by.startswith(BUTLER_WAIVER_PREFIX)
                else ""
            )
        )
    if not reason or not reason.strip():
        raise MustDoError("a waiver needs a reason")
    return _resolve_item(
        metadata,
        item_id,
        status="waived",
        fields={"waiver": {"by": waived_by, "reason": reason.strip()[:2_000]}},
        now=now,
    )


def waive_open_must_dos(
    metadata: Mapping[str, Any],
    *,
    review_id: str,
    reason: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """A later approving review waives every item still open."""

    for item in open_must_dos(metadata):
        metadata = waive_must_do(
            metadata,
            str(item["id"]),
            waived_by=f"independent_review:{review_id}",
            reason=reason,
            now=now,
        )
    return dict(metadata)


def supersede_must_dos(
    metadata: Mapping[str, Any],
    item_ids: list[str],
    *,
    review_id: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """A later review's must-do list replaces the open items it was shown.

    Only the given ids are touched: an item added after the reviewer's packet
    was built stays open for the next review.
    """

    shown = set(item_ids)
    for item in open_must_dos(metadata):
        if item.get("id") in shown:
            metadata = waive_must_do(
                metadata,
                str(item["id"]),
                waived_by=f"independent_review:{review_id}",
                reason=(
                    f"superseded by independent review {review_id}, which "
                    "restated what is still owed"
                ),
                now=now,
            )
    return dict(metadata)


def _resolve_item(
    metadata: Mapping[str, Any],
    item_id: str,
    *,
    status: str,
    fields: dict[str, Any],
    now: datetime | None,
) -> dict[str, Any]:
    items = must_dos(metadata)
    for index, item in enumerate(items):
        if item.get("id") != item_id:
            continue
        if item.get("status") != "open":
            raise MustDoError(f"must-do {item_id} is already {item.get('status')}")
        items[index] = {
            **item,
            **fields,
            "status": status,
            "resolved_at": (now or utc_now()).isoformat(),
        }
        return {**metadata, MUST_DOS_KEY: items}
    raise MustDoError(f"no must-do {item_id} on this goal")


_COMMIT = re.compile(r"[0-9a-fA-F]{7,64}")
_REPO_PATH = re.compile(r"[A-Za-z0-9._/@+-][A-Za-z0-9._/@+ -]{0,999}")


def evidence_repos(environ: Mapping[str, str] | None = None) -> tuple[str, ...]:
    env = os.environ if environ is None else environ
    return tuple(
        item.strip()
        for item in (env.get(EVIDENCE_REPOS_ENV) or "").split(",")
        if item.strip()
    )


def _under(path: str, roots: tuple[str, ...]) -> bool:
    resolved = os.path.realpath(path)
    for root in roots:
        real = os.path.realpath(root)
        if resolved == real or resolved.startswith(real.rstrip("/") + "/"):
            return True
    return False


def verify_artifact(
    artifact: Mapping[str, Any],
    *,
    evidence_roots: tuple[str, ...],
    repos: tuple[str, ...],
    git: str = "git",
) -> dict[str, Any]:
    """Verify an artifact Butler cites for a must-do; returns the evidence.

    ``{"kind": "commit", "repo": <configured repo>, "commit": <sha>,
    "path": <optional committed path>}`` is confirmed with ``git cat-file -e``.
    ``{"kind": "file", "path": <path>}`` must be an existing file under
    ``NEBULA_BUTLER_REVIEW_EVIDENCE_ROOTS``.
    """

    kind = artifact.get("kind")
    if kind == "file":
        path = artifact.get("path")
        if not isinstance(path, str) or not path:
            raise MustDoError("a file artifact needs a path")
        if not evidence_roots:
            raise MustDoError("set NEBULA_BUTLER_REVIEW_EVIDENCE_ROOTS")
        if not _under(path, evidence_roots):
            raise MustDoError(f"{path} is outside the evidence roots")
        if not Path(os.path.realpath(path)).is_file():
            raise MustDoError(f"{path} does not exist")
        return {
            "kind": "file",
            "path": os.path.realpath(path),
            "verified_by": "file_exists",
        }
    if kind == "commit":
        repo = artifact.get("repo")
        commit = artifact.get("commit")
        path = artifact.get("path")
        if not isinstance(repo, str) or not any(
            os.path.realpath(repo) == os.path.realpath(item) for item in repos
        ):
            raise MustDoError(
                f"the repository is not configured in {EVIDENCE_REPOS_ENV}"
            )
        if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
            raise MustDoError("a commit artifact needs a hexadecimal commit id")
        if path is not None and (
            not isinstance(path, str)
            or not _REPO_PATH.fullmatch(path)
            or path.startswith("/")
            or ".." in path.split("/")
        ):
            raise MustDoError("a committed path must be relative to the repository")
        target = f"{commit}^{{commit}}" if path is None else f"{commit}:{path}"
        try:
            result = subprocess.run(
                [git, "-C", os.path.realpath(repo), "cat-file", "-e", target],
                capture_output=True,
                timeout=20,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise MustDoError(f"git could not check the artifact: {exc}") from exc
        if result.returncode != 0:
            raise MustDoError(f"git cat-file -e {target} failed in the repository")
        return {
            "kind": "commit",
            "repo": os.path.realpath(repo),
            "commit": commit,
            "path": path,
            "verified_by": "git_cat_file",
        }
    raise MustDoError("artifact kind must be 'commit' or 'file'")


def must_do_resolve(
    goal: ChatGoal,
    item_id: str,
    *,
    artifact: Mapping[str, Any],
    evidence_roots: tuple[str, ...],
    repos: tuple[str, ...],
    now: datetime | None = None,
) -> dict[str, Any]:
    """Satisfy one open must-do with a verified artifact; returns new metadata.

    This is Butler's only must-do route: it takes an artifact, never a
    waiver, and Core verifies the artifact before the item changes.
    """

    if not any(item.get("id") == item_id for item in open_must_dos(goal)):
        raise MustDoError(f"no open must-do {item_id} on this goal")
    evidence = verify_artifact(artifact, evidence_roots=evidence_roots, repos=repos)
    return _resolve_item(
        goal.metadata,
        item_id,
        status="satisfied",
        fields={"evidence": evidence},
        now=now,
    )


# --------------------------------------------------------------------------
# Closure request rate limit
# --------------------------------------------------------------------------


def closure_request_limit(environ: Mapping[str, str] | None = None) -> int | None:
    """The operator's daily closure-request cap, or None for no cap (the default)."""

    env = os.environ if environ is None else environ
    raw = (env.get(CLOSURE_REQUESTS_ENV) or "").strip()
    try:
        value = int(raw)
    except ValueError:  # diagnostic-expected: unset or malformed env means no cap
        return None
    return value if value >= 1 else None


_UNCOUNTED_OUTCOMES = frozenset({"rate_limited", "open_must_dos"})


def closure_requests_in_window(goal: ChatGoal, now: datetime) -> int:
    """Counted closure requests in the window.

    Rate-limited refusals do not count, and neither do the ``open_must_dos``
    refusals of older Cores: they held no proposal and reached no reviewer.
    """

    since = now - CLOSURE_WINDOW
    count = 0
    for entry in goal.metadata.get(CLOSURE_REQUESTS_KEY) or []:
        if not isinstance(entry, dict) or entry.get("outcome") in _UNCOUNTED_OUTCOMES:
            continue
        try:
            at = datetime.fromisoformat(str(entry.get("at")))
        except ValueError:  # diagnostic-expected: an unreadable stamp counts as recent
            count += 1
            continue
        if at >= since:
            count += 1
    return count


def with_closure_request(
    metadata: Mapping[str, Any], entry: dict[str, Any]
) -> dict[str, Any]:
    history = [*(metadata.get(CLOSURE_REQUESTS_KEY) or []), entry]
    return {**metadata, CLOSURE_REQUESTS_KEY: history[-CLOSURE_REQUEST_HISTORY_LIMIT:]}


async def record_closure_request(
    store: Any, get_goal: Callable[[str], Any], session_id: str, entry: dict[str, Any]
) -> ChatGoal:
    """Append one closure request outcome to the goal, on its newest revision."""

    for attempt in range(1, REVISE_ATTEMPTS + 1):
        goal = await get_goal(session_id)
        try:
            return await store.update(
                ChatGoal,
                goal.id,
                {"metadata": with_closure_request(goal.metadata, entry)},
                expected_revision=goal.revision,
            )
        except RevisionConflict:
            # diagnostic-expected: a usage charge moved the revision; the
            # request is recorded again on the newest goal.
            if attempt == REVISE_ATTEMPTS:
                raise
    raise RuntimeError("goal kept changing; the closure request was not recorded")


def closure_request_refusal(
    goal: ChatGoal,
    texts: list[str],
    *,
    now: datetime,
    limit: int | None = None,
) -> tuple[str, str] | None:
    """Why the goal's own closure request is refused, or None.

    Returns ``(outcome, reason)``; outcome is ``rate_limited`` or
    ``forged_signoff``. Open must-dos do not refuse the request: the goal's
    agent answers them with evidence, so Core holds the completion for an
    independent closure review (``agent_completion_changes``), which alone can
    close them.
    """

    allowed = closure_request_limit() if limit is None else limit
    if allowed is not None and closure_requests_in_window(goal, now) >= allowed:
        return (
            "rate_limited",
            f"this goal already requested closure {allowed} times in the last 24 "
            f"hours ({CLOSURE_REQUESTS_ENV}={allowed}); keep working on the "
            "open evidence and request closure later",
        )
    flagged = [line for text in texts for line in detect_forged_signoff(text)]
    if flagged:
        return (
            "forged_signoff",
            "the completion proposal claims a supervisor or reviewer sign-off or "
            "verdict, which only Core's independent reviewer can record; remove "
            "these lines: " + " | ".join(flagged[:5]),
        )
    return None


# --------------------------------------------------------------------------
# Butler completion gate
# --------------------------------------------------------------------------


def butler_waived_latest_review(
    goal: ChatGoal, environ: Mapping[str, str] | None = None
) -> bool:
    """Whether Butler, with the operator's switch on, waived the latest review.

    True only while waivers are enabled, the goal has a Core-recorded review
    that left must-dos, Butler waived at least one of them, and every one of
    them is now waived or satisfied (none is open).
    """

    from .butler_independent_review import REVIEW_KEY

    if not butler_waivers_enabled(environ):
        return False
    record = goal.metadata.get(REVIEW_KEY)
    if not isinstance(record, dict) or not record.get("id"):
        return False
    latest = [
        item
        for item in must_dos(goal)
        if item.get("source_review_id") == record["id"]
    ]
    if not latest or any(item.get("status") == "open" for item in latest):
        return False
    return any(
        item.get("status") == "waived"
        and str((item.get("waiver") or {}).get("by", "")).startswith(
            BUTLER_WAIVER_PREFIX
        )
        for item in latest
    )


def butler_completion_gate(
    goal: ChatGoal,
    goal_model: str | None,
    *,
    completion_summary: str | None = None,
    session: Any = None,
) -> tuple[bool, str]:
    """Whether Butler's ``complete`` goal action may proceed."""

    from .butler_independent_review import independent_review_approves

    steered = butler_steered(goal)
    if goal.completion_requires_review or steered:
        approved, why = independent_review_approves(goal, goal_model, session=session)
        if not approved and butler_waived_latest_review(goal):
            # The operator let Butler overrule the latest review: every
            # must-do it left was waived by Butler with a recorded reason.
            approved, why = True, "Butler waived the latest review's must-dos"
        if not approved:
            if steered and not goal.completion_requires_review:
                why += " (Butler steered this goal: " + "; ".join(steered) + ")"
            return False, why
    pending = open_must_dos(goal)
    if pending:
        return False, (
            "open review must-dos remain ("
            + ", ".join(str(item["id"]) for item in pending[:10])
            + "); resolve them with nebula.supervisor.must_do_resolve or leave a "
            "waiver to the operator"
        )
    flagged = detect_forged_signoff(completion_summary)
    if flagged:
        return False, "the completion summary claims a sign-off: " + flagged[0]
    return True, "completion allowed"


# --------------------------------------------------------------------------
# Butler operation: resolve a must-do with an artifact
# --------------------------------------------------------------------------


class ButlerMustDoResolver:
    """Butler tool that satisfies one must-do with a Core-verified artifact."""

    def __init__(
        self,
        store: Any,
        work: Any,
        project_id: str,
        *,
        policy_loader: Callable[[], Any] | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self.store = store
        self.work = work
        self.project_id = project_id
        self._policy_loader = policy_loader
        self._environ = environ

    def _policy(self) -> Any:
        if self._policy_loader is not None:
            return self._policy_loader()
        from .butler_supervisor_policy import load_policy

        return load_policy()

    async def resolve(self, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            return await self._resolve(arguments)
        except (ValueError, PermissionError) as error:
            # The goal update is the only write and it returns at once, so a
            # refusal here (including MustDoError) changed nothing.
            raise refused_before_execution(error)

    async def _resolve(self, arguments: dict[str, Any]) -> dict[str, Any]:
        policy = self._policy()
        policy.require_enabled()
        session_id = arguments.get("session_id")
        item_id = arguments.get("item_id")
        artifact = arguments.get("artifact")
        if not isinstance(session_id, str) or not isinstance(item_id, str):
            raise ValueError("session_id and item_id are required")
        if not isinstance(artifact, dict):
            raise ValueError(
                "an artifact is required; waive with nebula.supervisor.must_do_waive"
            )
        if "waive" in arguments or "waiver" in arguments:
            raise PermissionError("must_do_resolve does not waive; use must_do_waive")
        repos = evidence_repos(self._environ) or tuple(policy.forensics_repos)
        for attempt in range(1, REVISE_ATTEMPTS + 1):
            goal = await self.work.goals.get(session_id)
            if goal.engagement_id != self.project_id:
                raise ValueError("the goal belongs to a different project")
            metadata = must_do_resolve(
                goal,
                item_id,
                artifact=artifact,
                evidence_roots=tuple(policy.evidence_roots),
                repos=repos,
            )
            try:
                updated = await self.store.update(
                    ChatGoal,
                    goal.id,
                    {"metadata": metadata},
                    expected_revision=goal.revision,
                )
            except RevisionConflict:
                # diagnostic-expected: a usage charge moved the revision; the
                # artifact is verified again on the newest goal.
                if attempt == REVISE_ATTEMPTS:
                    raise
                continue
            item = next(i for i in must_dos(updated) if i.get("id") == item_id)
            return {
                "goal_id": updated.id,
                "item": item,
                "open_must_dos": [i["id"] for i in open_must_dos(updated)],
            }
        raise RuntimeError("goal kept changing; the must-do was not resolved")

    async def waive(self, arguments: dict[str, Any]) -> dict[str, Any]:
        policy = self._policy()
        policy.require_enabled()
        if not butler_waivers_enabled(self._environ):
            raise PermissionError(
                f"Butler may waive a must-do only when the operator sets "
                f"{BUTLER_WAIVERS_ENV}=1"
            )
        session_id = arguments.get("session_id")
        item_ids = arguments.get("item_ids")
        reason = arguments.get("reason")
        if not isinstance(session_id, str) or not isinstance(reason, str):
            raise ValueError("session_id and reason are required")
        for attempt in range(1, REVISE_ATTEMPTS + 1):
            goal = await self.work.goals.get(session_id)
            if goal.engagement_id != self.project_id:
                raise ValueError("the goal belongs to a different project")
            targets = (
                [str(item["id"]) for item in open_must_dos(goal)]
                if item_ids in (None, "all_open")
                else list(item_ids)
            )
            if not targets:
                raise MustDoError("this goal has no open must-do to waive")
            metadata: Mapping[str, Any] = goal.metadata
            for item_id in targets:
                metadata = waive_must_do(
                    metadata,
                    item_id,
                    waived_by=f"{BUTLER_WAIVER_PREFIX}{self.project_id}",
                    reason=reason,
                    allow_butler=True,
                )
            try:
                updated = await self.store.update(
                    ChatGoal,
                    goal.id,
                    {"metadata": dict(metadata)},
                    expected_revision=goal.revision,
                )
            except RevisionConflict:
                # diagnostic-expected: a usage charge moved the revision; the
                # waivers are applied again on the newest goal.
                if attempt == REVISE_ATTEMPTS:
                    raise
                continue
            return {
                "goal_id": updated.id,
                "waived": targets,
                "open_must_dos": [i["id"] for i in open_must_dos(updated)],
                "completion_allowed": butler_waived_latest_review(
                    updated, self._environ
                ),
            }
        raise RuntimeError("goal kept changing; the must-dos were not waived")

    def actions(self) -> list[AnalysisTool]:
        waiver = AnalysisTool(
            ToolSpec(
                name="nebula.supervisor.must_do_waive",
                description=(
                    "Waive open review MUST-DOs on one goal, with a reason Core "
                    "records as Butler's waiver. Available only when the operator "
                    f"sets {BUTLER_WAIVERS_ENV}=1. Pass item_ids, or omit them to "
                    "waive every open must-do. Once every must-do of the latest "
                    "independent review is waived or satisfied, Butler may "
                    "complete the goal without an approving review. Never quote "
                    "or invent a review verdict."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "session_id": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 200,
                        },
                        "item_ids": {
                            "type": "array",
                            "items": {
                                "type": "string",
                                "minLength": 1,
                                "maxLength": 200,
                            },
                            "minItems": 1,
                            "maxItems": MUST_DO_LIMIT,
                        },
                        "reason": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 2_000,
                        },
                    },
                    "required": ["session_id", "reason"],
                    "additionalProperties": False,
                },
                output_schema={"type": "object", "additionalProperties": True},
                risk_class=RiskClass.WORKSPACE_WRITE,
                idempotency=IdempotencyBehavior.NON_IDEMPOTENT,
            ),
            self.waive,
        )
        return [
            *([waiver] if butler_waivers_enabled(self._environ) else []),
            AnalysisTool(
                ToolSpec(
                    name="nebula.supervisor.must_do_resolve",
                    description=(
                        "Mark one open MUST-DO from an independent review satisfied "
                        "by citing an artifact Core verifies: a commit (and "
                        "optional committed path) in a repository configured in "
                        "NEBULA_BUTLER_REVIEW_EVIDENCE_REPOS, confirmed with git "
                        "cat-file -e, or an existing file under the review "
                        "evidence roots. It never waives: the operator, a later "
                        "independent review or, when the operator allows it, "
                        "nebula.supervisor.must_do_waive can."
                    ),
                    input_schema={
                        "type": "object",
                        "properties": {
                            "session_id": {
                                "type": "string",
                                "minLength": 1,
                                "maxLength": 200,
                            },
                            "item_id": {
                                "type": "string",
                                "minLength": 1,
                                "maxLength": 200,
                            },
                            "artifact": {
                                "type": "object",
                                "properties": {
                                    "kind": {
                                        "type": "string",
                                        "enum": ["commit", "file"],
                                    },
                                    "repo": {"type": "string", "maxLength": 1_000},
                                    "commit": {"type": "string", "maxLength": 64},
                                    "path": {"type": "string", "maxLength": 1_000},
                                },
                                "required": ["kind"],
                                "additionalProperties": False,
                            },
                        },
                        "required": ["session_id", "item_id", "artifact"],
                        "additionalProperties": False,
                    },
                    output_schema={"type": "object", "additionalProperties": True},
                    risk_class=RiskClass.WORKSPACE_WRITE,
                    idempotency=IdempotencyBehavior.NON_IDEMPOTENT,
                ),
                self.resolve,
            )
        ]
