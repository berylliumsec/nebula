"""The results callback contract shared by Core and the supervisor's API workers.

A background command posts its results with its own key, never the operator's
token. An API worker checks that key before it saves a durable command, so this
module stays free of the execution runtime that only project workers load.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from typing import Any, Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .domain import CommandExecution, CommandExecutionStatus
from .storage import NebulaStore, NotFoundError

MAX_RESULTS_STDOUT_CHARACTERS = 64 * 1024
MAX_RESULTS_OUTPUT_BYTES = 64 * 1024
# The largest JSON body a valid results POST can need: the summary, stdout
# and output at their limits, with room for JSON escaping.
MAX_PROCESS_RESULTS_BODY_BYTES = 1024 * 1024
PROCESS_RESULTS_TOO_LARGE = (
    "results body exceeds 1 MiB; keep summary within 1,000 characters, stdout "
    "within 65,536 characters and output within 64 KiB of JSON"
)
INVALID_RESULTS_KEY = "invalid results API key"

# How long an API worker waits for the project's worker before it acknowledges
# saved results as queued, and how many posts may wait at once. A command's
# post never takes the operator's viewer capacity.
PROCESS_RESULTS_ACK_WAIT_SECONDS = 5.0
PROCESS_RESULTS_SLOTS = 4

_PROCESS_ID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_RESULTS_PATH = re.compile(rf"/api/v1/automation-processes/({_PROCESS_ID})/results")
# Durable principal of results an API worker accepted: the process and the
# digest of the key it presented. The key itself is never saved.
_RESULTS_ACTOR = re.compile(rf"process-results:({_PROCESS_ID}):([0-9a-f]{{64}})")


class ProcessResultsRequest(BaseModel):
    """What a background command POSTs to its results URL."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["complete", "failed"] = "complete"
    summary: str | None = Field(default=None, max_length=1_000)
    exit_code: int | None = Field(default=None, ge=0, le=255)
    output: dict[str, Any] = Field(default_factory=dict)
    stdout: str = Field(default="", max_length=MAX_RESULTS_STDOUT_CHARACTERS)

    @field_validator("output")
    @classmethod
    def _bounded_output(cls, value: dict[str, Any]) -> dict[str, Any]:
        size = len(
            json.dumps(
                value, ensure_ascii=False, separators=(",", ":"), default=str
            ).encode("utf-8")
        )
        if size > MAX_RESULTS_OUTPUT_BYTES:
            raise ValueError(
                f"output is {size} bytes of JSON; the limit is "
                f"{MAX_RESULTS_OUTPUT_BYTES}. Write larger results to a file in "
                "the workspace and name it in output."
            )
        return value

    def posted_content(self) -> dict[Literal["stdout", "output"], bytes]:
        """The exact bytes kept as evidence for each part that was posted."""
        content: dict[Literal["stdout", "output"], bytes] = {}
        if self.stdout:
            content["stdout"] = self.stdout.encode("utf-8")
        if self.output:
            content["output"] = json.dumps(
                self.output, ensure_ascii=False, indent=2, sort_keys=True, default=str
            ).encode("utf-8")
        return content


class ProcessResultsAccepted(BaseModel):
    """The results webhook's acknowledgement.

    It confirms what Core recorded without echoing the process record back;
    a command that prints the response then keeps only this in its stdout.
    """

    accepted: Literal[True] = True
    process_id: str
    status: CommandExecutionStatus
    exit_code: int | None = None


def command_execution_id(process_id: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"nebula:automation-execution:{process_id}"))


def results_key_digest(api_key: str) -> str:
    # Header text can hold any latin-1 byte; it must mismatch, never raise.
    return hashlib.sha256(api_key.encode("utf-8", "surrogateescape")).hexdigest()


def results_key_matches(execution: CommandExecution | None, digest: str) -> bool:
    """Whether a key digest is this command's own, compared in constant time."""
    expected = execution.metadata.get("results_key_sha256") if execution else None
    known = isinstance(expected, str)
    return (
        hmac.compare_digest(
            (expected if known else "0" * 64).encode("utf-8"), digest.encode("utf-8")
        )
        and known
    )


async def authenticate_process_results(
    store: NebulaStore, process_id: str, digest: str
) -> CommandExecution | None:
    """The one command this key belongs to, or None.

    An unknown process and a wrong key are the same answer, so the route never
    confirms which process IDs exist.
    """
    execution = None
    if re.fullmatch(_PROCESS_ID, process_id):
        try:
            execution = await store.get(
                CommandExecution, command_execution_id(process_id)
            )
        except NotFoundError:
            # diagnostic-expected: an unknown process is refused like a wrong key.
            pass
    return execution if results_key_matches(execution, digest) else None


def process_results_path(process_id: str) -> str:
    return f"/api/v1/automation-processes/{process_id}/results"


def is_process_results_request(method: str, path: str) -> bool:
    return method == "POST" and _RESULTS_PATH.fullmatch(path) is not None


def process_results_actor(process_id: str, digest: str) -> str:
    return f"process-results:{process_id}:{digest}"


def parse_process_results_actor(actor: str | None) -> tuple[str, str] | None:
    """Return (process ID, key digest) for a results principal."""
    match = _RESULTS_ACTOR.fullmatch(actor or "")
    return (match[1], match[2]) if match else None


def process_results_actor_allows(actor: str, method: str, path: str) -> bool:
    """A results principal may post its own command's results and nothing else."""
    parsed = parse_process_results_actor(actor)
    return (
        parsed is not None
        and method == "POST"
        and path == (process_results_path(parsed[0]))
    )


def canonical_process_results(request: ProcessResultsRequest) -> bytes:
    """The validated results in one encoding, so an equal repeat is one request."""
    return json.dumps(
        request.model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def process_results_key(canonical: bytes) -> str:
    """Durable idempotency key of these exact results."""
    return "process-results-" + hashlib.sha256(canonical).hexdigest()
