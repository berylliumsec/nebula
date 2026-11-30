"""A Codex account that offers the route every Butler goal runs on.

Butler goals run only on Codex ``gpt-6-sol`` (medium effort by default) and Daybreak
Blue, through an account with confirmed usage or credits. Tests that create
Butler goals add this account and a measured quota.
"""

from __future__ import annotations

from typing import Any

from nebula.v3.domain import (
    HarnessCapabilities,
    HarnessKind,
    HarnessModelOptions,
    HarnessProfile,
    HarnessRuntimeOption,
)


async def butler_goal_codex(
    store: Any, work: Any | None = None, *, name: str = "Goal Codex"
) -> HarnessProfile:
    """Create the account and, given ``work``, report included usage for it."""

    profile = await store.create(
        HarnessProfile(
            name=name,
            kind=HarnessKind.CODEX_APP_SERVER,
            executable="/bin/true",
            default_model="gpt-6-sol",
            privacy={"local_only": True},
            capabilities=HarnessCapabilities(
                models=["gpt-6.1-sol", "gpt-6-sol"],
                model_options=[
                    HarnessModelOptions(
                        model="gpt-6.1-sol",
                        reasoning_efforts=[HarnessRuntimeOption(id="max", label="Max")],
                        cyber_access_programs=["standard"],
                    ),
                    HarnessModelOptions(
                        model="gpt-6-sol",
                        reasoning_efforts=[
                            HarnessRuntimeOption(id="medium", label="Medium"),
                            HarnessRuntimeOption(id="max", label="Max"),
                        ],
                        cyber_access_programs=["daybreakBlue"],
                    ),
                ],
            ),
        )
    )
    if work is not None:
        measured(work)
    return profile


def measured(work: Any) -> None:
    """Every account reports included usage left."""

    async def quota(_project_id: str, _arguments: dict[str, Any]) -> dict[str, Any]:
        return {"state": "available", "snapshots": [{"remaining_percent": 75.0}]}

    work.harness_quota = quota
