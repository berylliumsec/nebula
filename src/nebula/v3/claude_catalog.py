"""The models a Claude account offers, as its own CLI reports them.

The CLI answers ``initialize`` with its model catalog: selectable values
(aliases such as ``opus`` and exact ids), the model each one resolves to, and
the effort levels it supports. Check and every newly opened Claude session
save that answer on the profile, so a model the CLI learns about needs no
Nebula release. Nebula keeps no Claude model list of its own.
"""

from __future__ import annotations

from typing import Any

from .domain import (
    HarnessCapabilities,
    HarnessModelOptions,
    HarnessRuntimeOption,
)

_EFFORT_LABELS = {"xhigh": "Extra high"}
_LONG_CONTEXT = "[1m]"
_MAX_MODELS = 200


def claude_model_options(initialize: Any) -> list[HarnessModelOptions]:
    """The models in a CLI ``initialize`` answer; empty when it lists none.

    ``default`` is not a model: a profile without a model already means it.
    The model an alias resolves to is offered too, so it can be pinned, and a
    long-context value also offers its plain name, which the CLI accepts.
    """

    entries = initialize.get("models") if isinstance(initialize, dict) else None
    found: dict[str, HarnessModelOptions] = {}
    listed: list[tuple[str, dict[str, Any]]] = []
    derived: list[tuple[str, dict[str, Any]]] = []
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        for key, target in (("value", listed), ("resolvedModel", derived)):
            name = entry.get(key)
            if not isinstance(name, str) or not name.strip() or len(name) > 500:
                continue
            name = name.strip()
            if name == "default":
                continue
            target.append((name, entry))
            if name.endswith(_LONG_CONTEXT):
                derived.append((name.removesuffix(_LONG_CONTEXT), entry))
    # The CLI's own entry for a name wins over one derived from an alias.
    for name, entry in [*listed, *derived]:
        if name in found or len(found) >= _MAX_MODELS:
            continue
        levels = entry.get("supportedEffortLevels")
        efforts = dict.fromkeys(
            level
            for level in (levels if isinstance(levels, list) else [])
            if isinstance(level, str) and 0 < len(level) <= 100
        )
        found[name] = HarnessModelOptions(
            model=name,
            reasoning_efforts=[
                HarnessRuntimeOption(
                    id=level, label=_EFFORT_LABELS.get(level, level.capitalize())
                )
                for level in list(efforts)[:32]
            ],
        )
    return list(found.values())


def claude_model_fields(
    options: list[HarnessModelOptions],
    *,
    default_model: str | None,
    stored: HarnessCapabilities,
) -> dict[str, Any]:
    """``models`` and ``model_options`` to save for a profile.

    Without a reported catalog the saved one stays. The profile's own default
    model is always offered: the CLI accepts ids its catalog does not list.
    """

    if not options:
        options = list(stored.model_options)
        named = {item.model for item in options}
        options += [
            HarnessModelOptions(model=model)
            for model in stored.models
            if model not in named
        ]
    if default_model and all(item.model != default_model for item in options):
        # Its efforts are unknown, so offer those the CLI knows for any model.
        efforts = {
            effort.id: effort for item in options for effort in item.reasoning_efforts
        }
        options = [
            HarnessModelOptions(
                model=default_model, reasoning_efforts=list(efforts.values())[:32]
            ),
            *options,
        ]
    return {"models": [item.model for item in options], "model_options": options}
