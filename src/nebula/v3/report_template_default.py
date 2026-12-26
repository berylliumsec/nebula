"""Keep one default report template per project."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from .domain import ReportTemplate
from .storage import EntityRow, NebulaStore


async def save_default_template(
    store: NebulaStore,
    template: ReportTemplate,
    changes: dict[str, Any] | None = None,
    *,
    expected_revision: int | None = None,
) -> ReportTemplate:
    """Save ``template`` as its project's default, in place of any other one.

    ``changes`` updates the stored template; without them it is created. Both
    writes commit together, so a failure keeps the previous default.
    """

    async with store.transaction(immediate=True) as transaction:
        # Two browsers choosing at once take turns; the later choice wins.
        await transaction.lock_project(template.engagement_id)
        others = await transaction.session.scalars(
            select(EntityRow.id).where(
                EntityRow.kind == ReportTemplate.entity_kind,
                EntityRow.engagement_id == template.engagement_id,
                EntityRow.id != template.id,
                EntityRow.payload["is_default"].as_boolean().is_(True),
            )
        )
        for other_id in list(others):
            await transaction.update(ReportTemplate, other_id, {"is_default": False})
        if changes is None:
            await transaction.add(template)
            return template
        return await transaction.update(
            ReportTemplate, template.id, changes, expected_revision=expected_revision
        )
