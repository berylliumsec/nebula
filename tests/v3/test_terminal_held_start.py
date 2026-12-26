"""A terminal start that Core holds is not offered for a retry."""

from nebula.v3.container_terminal import ContainerTerminalError
from nebula.v3.memory_policy import MemoryEnforcementUnavailable
from nebula.v3.sandbox import SandboxUnavailable


def _start_failure(cause: Exception | None) -> ContainerTerminalError:
    try:
        try:
            raise SandboxUnavailable("not started") from cause
        except SandboxUnavailable as exc:
            raise ContainerTerminalError(
                "runner_unavailable", str(exc), status_code=503
            ) from exc
    except ContainerTerminalError as error:
        return error


def test_only_a_held_terminal_start_is_not_offered_for_retry():
    held = _start_failure(MemoryEnforcementUnavailable("held"))
    assert held.retryable is False
    assert _start_failure(None).retryable is True
    assert ContainerTerminalError("terminal_not_found", "gone").retryable is False
