"""Diagnostic incident, sensitive-detail and export routes.

The project kernel and the host both serve these, so the confirmation,
allowlist and audit rules are written once. Each process supplies only how it
reads its own health and how it starts a retry.
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from pydantic import Field
from starlette.background import BackgroundTask

from .diagnostic_guidance import DiagnosticIncident
from .diagnostic_sensitive import SensitiveDetailUnavailable
from .diagnostics import DiagnosticManager, record_caught_exception
from .domain import HarnessSession, HarnessTurn, NebulaModel
from .storage import NebulaStore


class DiagnosticIncidentResolveRequest(NebulaModel):
    records: list[dict[str, Any]] = Field(default_factory=list, max_length=500)


class DiagnosticIncidentActionRequest(NebulaModel):
    confirmed: bool = False
    operator_id: str = Field(default="local-operator", min_length=1, max_length=128)


class DiagnosticSensitiveDetailRequest(NebulaModel):
    confirmed: bool = False
    action: Literal["reveal", "copy"] = "reveal"
    operator_id: str = Field(default="local-operator", min_length=1, max_length=128)


def diagnostic_incident_router(
    *,
    store: NebulaStore,
    manager: Callable[[], DiagnosticManager],
    performance: Callable[[], dict[str, Any]],
    harness_health: Callable[[str], Awaitable[Any]],
    retry_turn: Callable[[str, str], Awaitable[dict[str, Any]]],
) -> APIRouter:
    """Mount under ``/api/v1`` with the caller's authentication dependency.

    ``harness_health`` takes a harness profile ID. ``retry_turn`` takes a
    harness turn ID and the operator ID and says what it started.
    """

    router = APIRouter(prefix="/diagnostics", tags=["diagnostics"])

    async def incident_or_404(error_id: str) -> dict[str, Any]:
        incident = await asyncio.to_thread(manager().incident, error_id)
        if incident is None:
            raise HTTPException(status_code=404, detail="diagnostic incident not found")
        return incident

    @router.post("/incidents/resolve", response_model=list[DiagnosticIncident])
    async def resolve_diagnostic_incidents(
        request: DiagnosticIncidentResolveRequest,
    ) -> list[dict[str, Any]]:
        diagnostics = manager()
        recent = await asyncio.to_thread(diagnostics.recent_errors, limit=500)
        records = [*recent, *request.records]
        return diagnostics.resolve_incidents(records[-500:])

    @router.get("/incidents/{error_id}", response_model=DiagnosticIncident)
    async def get_diagnostic_incident(error_id: str) -> dict[str, Any]:
        return await incident_or_404(error_id)

    @router.post("/incidents/{error_id}/actions/{action_id}")
    async def run_diagnostic_incident_action(
        error_id: str,
        action_id: str,
        request: DiagnosticIncidentActionRequest,
    ) -> dict[str, Any]:
        diagnostics = manager()
        incident = await incident_or_404(error_id)
        actions = {
            item["id"]: item
            for item in incident.get("actions", [])
            if isinstance(item, dict) and isinstance(item.get("id"), str)
        }
        action = actions.get(action_id)
        if action is None:
            raise HTTPException(
                status_code=404, detail="diagnostic action is not allowed"
            )
        if not action.get("enabled", True):
            raise HTTPException(
                status_code=409,
                detail=action.get("disabled_reason")
                or "diagnostic action is currently unavailable",
            )
        if action.get("confirmation_required") and not request.confirmed:
            raise HTTPException(
                status_code=409,
                detail="operator confirmation is required for this diagnostic action",
            )
        primary = incident["primary"]
        metadata = primary.get("metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        entity_id = metadata.get("entity_id")
        harness_turn_id = (
            entity_id
            if metadata.get("entity_type") == "harness_turn"
            and isinstance(entity_id, str)
            else None
        )
        result: dict[str, Any]
        if action.get("kind") == "navigate":
            result = {
                "kind": "navigate",
                "destination": action.get("destination"),
                "status": "ready",
            }
        elif action.get("kind") == "health_check":
            feature = str(primary.get("feature") or "diagnostics")
            if feature == "harnesses" and harness_turn_id is not None:
                turn = await store.get(HarnessTurn, harness_turn_id)
                session = await store.get(HarnessSession, turn.harness_session_id)
                health_result = await harness_health(session.harness_profile_id)
                health_payload: Any = health_result.model_dump(mode="json")
            else:
                health_payload = {
                    "diagnostics": diagnostics.status(),
                    "storage": (await store.database.health()),
                }
            still_active = await asyncio.to_thread(diagnostics.incident, error_id)
            result = {
                "kind": "health_check",
                "status": "completed",
                "health": health_payload,
                "incident_active": still_active is not None,
            }
        elif action.get("kind") == "retry":
            if harness_turn_id is None:
                raise HTTPException(
                    status_code=409,
                    detail="the failed operation is not retained in a retryable form",
                )
            result = {
                "kind": "retry",
                "original_turn_id": harness_turn_id,
                **(await retry_turn(harness_turn_id, request.operator_id)),
            }
        else:
            raise HTTPException(
                status_code=404, detail="diagnostic action is not allowed"
            )
        diagnostics.record(
            "info",
            "diagnostics",
            "diagnostics.incident.action_completed",
            "An allowlisted diagnostic incident action completed.",
            error_id=error_id,
            outcome="success",
            stage="incident-action",
            metadata={"operator_id": request.operator_id, "action": action_id},
            force=True,
        )
        return {"error_id": error_id, "action_id": action_id, "result": result}

    @router.post("/incidents/{error_id}/sensitive-detail")
    async def reveal_diagnostic_sensitive_detail(
        error_id: str,
        request: DiagnosticSensitiveDetailRequest,
    ) -> JSONResponse:
        if not request.confirmed:
            raise HTTPException(
                status_code=409,
                detail="operator confirmation is required to access sensitive diagnostic detail",
            )
        try:
            detail = await asyncio.to_thread(
                manager().reveal_sensitive_detail,
                error_id,
                operator_id=request.operator_id,
                action=request.action,
            )
        except SensitiveDetailUnavailable as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return JSONResponse(
            content={
                "error_id": error_id,
                "action": request.action,
                "detail": detail,
            },
            headers={"Cache-Control": "no-store"},
        )

    @router.post("/export")
    async def export_diagnostics() -> FileResponse:
        diagnostics = manager()
        export_dir = diagnostics.data_dir / "diagnostics-exports"
        export_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        destination = export_dir / f"nebula-diagnostics-{secrets.token_hex(8)}.zip"
        # The bundle drains the writer first and then zips the log directory,
        # neither of which belongs on the event loop.
        await asyncio.to_thread(
            diagnostics.export, destination, performance_snapshot=performance()
        )

        def remove_temporary_export() -> None:
            try:
                destination.unlink(missing_ok=True)
            except OSError as exc:
                record_caught_exception(
                    "api",
                    "api.api.caught_failure_007",
                    "A handled api operation raised an exception.",
                    exc,
                    stage="api",
                )
                diagnostics.record(
                    "error",
                    "diagnostics",
                    "diagnostics.export_cleanup_failed",
                    "A temporary diagnostics export could not be removed.",
                    outcome="failure",
                    stage="export-cleanup",
                    retryable=True,
                    exception=exc,
                )

        return FileResponse(
            destination,
            media_type="application/zip",
            filename="nebula-diagnostics.zip",
            background=BackgroundTask(remove_temporary_export),
        )

    return router
