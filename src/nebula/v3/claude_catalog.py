"""The Claude Agent SDK harness's built-in model and effort lists.

The SDK has no catalog call, so a Claude profile's probe records these code
constants. A profile checked before they changed keeps an old copy until the
operator presses Check; ``HarnessProfile`` merges the current lists in on load
so Core's model and effort checks never refuse what this build supports.
"""

from __future__ import annotations

CLAUDE_ADVERTISED_MODELS = (
    "claude-opus-5-5",
    "claude-sonnet-5-5",
    "sonnet",
    "opus",
)
# Effort levels the Claude Agent SDK accepts (``ClaudeAgentOptions.effort``,
# sent to the CLI as ``--effort``). Each advertised model lists them so Core's
# session check accepts an explicit effort; none is a default, so a session
# that names no effort keeps the CLI's own default.
CLAUDE_REASONING_EFFORTS = (
    ("low", "Low", "Minimal thinking, fastest responses."),
    ("medium", "Medium", "Moderate thinking."),
    ("high", "High", "Deep reasoning."),
    ("xhigh", "Extra high", "Extended reasoning depth where the model supports it."),
    ("max", "Max", "Maximum effort."),
)

# The moving aliases the Claude CLI resolves to the current exact models.
# Core compares models for reviewer independence, so an alias must count as
# the model it stands for: otherwise ``opus`` could review ``claude-opus-5-5``.
CLAUDE_MODEL_ALIASES = {"opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-5"}


# Claude Code's own background, loop and scheduling tools. A harness session's
# ``--tools`` list already leaves them out; they are also disallowed so a CLI
# that ignores the list cannot start work that dies with the session. Nebula
# monitors, schedules and queues own standing work.
CLAUDE_BACKGROUND_TOOLS = frozenset(
    {
        "Monitor",
        "ScheduleWakeup",
        "CronCreate",
        "CronDelete",
        "CronList",
        "RemoteTrigger",
        "PushNotification",
        "Workflow",
        "TaskCreate",
        "TaskGet",
        "TaskList",
        "TaskOutput",
        "TaskStop",
        "TaskUpdate",
    }
)
