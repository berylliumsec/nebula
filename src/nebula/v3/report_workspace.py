"""Template reports: assembly, readiness checks, goal context, proposed edits.

A template report keeps a frozen copy of its project's template, the form
values the template defines and one prose section per template section.
Sections that name a target field are joined, in the template's assembly
order, into that field's submission text.

Butler drafts only from the goals the operator linked to the report and
never edits report text directly: it records a proposed edit that the
operator accepts or rejects.
"""

from __future__ import annotations

import hashlib
from typing import Any, Literal

from pydantic import Field

from .domain import (
    ButlerAgentReport,
    ChatGoal,
    ChatSession,
    NebulaModel,
    Report,
    ReportFieldKind,
    ReportProposedEdit,
    ReportStatus,
    ReportTemplate,
    ReportTemplateField,
    ReportTemplateSection,
    ReportTemplateSpec,
)
from .storage import ConflictError, NebulaStore, NotFoundError

GOAL_REPORT_LIMIT = 12
_TEXT_LIMIT = 4000


def browser_length(value: str) -> int:
    """Count characters the way an HTML maxlength does (UTF-16 code units)."""

    return len(value.encode("utf-16-le", "surrogatepass")) // 2


def template_report_fields(template: ReportTemplate) -> dict[str, Any]:
    """A new report's template snapshot, default values and seeded sections."""

    spec = template.spec
    return {
        "template_id": template.id,
        "template_snapshot": spec,
        "field_values": {
            field.key: field.default
            for field in spec.fields
            if field.default is not None and not field.assembled_from_sections
        },
        "sections": [
            {"key": section.key, "heading": section.heading, "body": section.scaffold}
            for section in spec.sections
        ],
    }


def assemble(report: Report) -> dict[str, str]:
    """Join each assembled field's sections in template order."""

    spec = report.template_snapshot
    if spec is None:
        return {}
    bodies = {section.key: section.body.strip() for section in report.sections}
    headings = {section.key: section.heading for section in spec.sections}
    assembled: dict[str, str] = {}
    for target, plan in spec.assembly.items():
        parts: list[str] = []
        for key in plan.sections:
            body = bodies.get(key, "")
            if not body:
                continue
            heading = headings.get(key, key)
            prefix = f"# {heading}" if plan.heading_style == "markdown" else heading
            parts.append(f"{prefix}\n\n{body}")
        assembled[target] = plan.separator.join(parts)
    return assembled


class ReadinessItem(NebulaModel):
    key: str = Field(min_length=1, max_length=200)
    target: Literal["field", "section"]
    ok: bool
    message: str = Field(min_length=1, max_length=500)


def _field_value(report: Report, field: ReportTemplateField) -> Any:
    if field.locked:
        return field.default
    return report.field_values.get(field.key, field.default)


def _options_for(
    report: Report, spec: ReportTemplateSpec, field: ReportTemplateField
) -> list[str] | None:
    if field.options_by is not None:
        parent = next(
            item for item in spec.fields if item.key == field.options_by.field
        )
        parent_value = _field_value(report, parent)
        if not isinstance(parent_value, str):
            return []
        return [option.value for option in field.options_by.map.get(parent_value, [])]
    if field.options:
        return [option.value for option in field.options]
    return None


def empty_text(item: ReportTemplateField | ReportTemplateSection) -> str:
    """What a printed report shows for a value nobody wrote."""

    return "Not provided (required)" if item.required else "—"


def report_field_texts(report: Report) -> list[tuple[ReportTemplateField, str]]:
    """Each form value as a reader sees it, in template order.

    Choices show their label. A value assembled from sections names them: the
    sections themselves are printed once, below the form.
    """

    spec = report.template_snapshot
    if spec is None:
        return []
    assembled = assemble(report)
    headings = {section.key: section.heading for section in spec.sections}
    result: list[tuple[ReportTemplateField, str]] = []
    for field in spec.fields:
        if field.assembled_from_sections or field.key in assembled:
            plan = spec.assembly.get(field.key)
            named = ", ".join(headings[key] for key in plan.sections) if plan else ""
            text = (
                f"Written in the sections below: {named}"
                if assembled.get(field.key, "").strip()
                else ""
            )
            result.append((field, text or empty_text(field)))
            continue
        value = _field_value(report, field)
        if field.kind is ReportFieldKind.CHECKBOX:
            text = "Yes" if value is True else "No"
            if value is not True and field.required:
                text = "No (required)"
        elif isinstance(value, list):
            text = "\n".join(f"• {item}" for item in value)
        elif isinstance(value, bool):
            text = "Yes" if value else "No"
        else:
            text = _option_label(report, spec, field, value or "")
        result.append((field, text if text.strip() else empty_text(field)))
    return result


def _option_label(
    report: Report, spec: ReportTemplateSpec, field: ReportTemplateField, value: str
) -> str:
    if field.kind not in {ReportFieldKind.SELECT, ReportFieldKind.RADIO}:
        return value
    options = field.options
    if field.options_by is not None:
        parent = next(
            item for item in spec.fields if item.key == field.options_by.field
        )
        parent_value = _field_value(report, parent)
        options = (
            field.options_by.map.get(parent_value, [])
            if isinstance(parent_value, str)
            else []
        )
    return next((item.label for item in options if item.value == value), value)


def readiness(report: Report) -> list[ReadinessItem]:
    """Check a template report against its template's limits.

    A failing item blocks marking the report final; drafts may fail freely.
    """

    spec = report.template_snapshot
    if spec is None:
        return []
    items: list[ReadinessItem] = []
    assembled = assemble(report)
    for field in spec.fields:
        if field.assembled_from_sections or field.key in assembled:
            value: Any = assembled.get(field.key, "")
        else:
            value = _field_value(report, field)
        label = field.label
        if field.kind is ReportFieldKind.FILE:
            count = len(value) if isinstance(value, list) else 0
            ok = count > 0 or not field.required
            items.append(
                ReadinessItem(
                    key=field.key,
                    target="field",
                    ok=ok,
                    message=f"{label}: {count} file(s)"
                    if ok
                    else f"{label} is required",
                )
            )
            continue
        if field.kind is ReportFieldKind.CHECKBOX:
            ok = value is True or not field.required
            items.append(
                ReadinessItem(
                    key=field.key,
                    target="field",
                    ok=ok,
                    message=label if ok else f"{label} must be checked",
                )
            )
            continue
        text = value if isinstance(value, str) else ""
        if not text.strip():
            items.append(
                ReadinessItem(
                    key=field.key,
                    target="field",
                    ok=not field.required,
                    message=f"{label} is required"
                    if field.required
                    else f"{label} is empty",
                )
            )
            continue
        allowed = _options_for(report, spec, field)
        if allowed is not None and field.kind in {
            ReportFieldKind.SELECT,
            ReportFieldKind.RADIO,
        }:
            ok = text in allowed
            items.append(
                ReadinessItem(
                    key=field.key,
                    target="field",
                    ok=ok,
                    message=(
                        f"{label} is a valid choice"
                        if ok
                        else f"{label} is not an allowed choice for this form"
                    ),
                )
            )
            continue
        length = browser_length(text)
        low = field.min_length or 0
        high = field.max_length
        ok = length >= low and (high is None or length <= high)
        bounds = f"{low}–{high:,}" if high is not None else f"at least {low}"
        items.append(
            ReadinessItem(
                key=field.key,
                target="field",
                ok=ok,
                message=f"{label} {bounds} characters ({length:,})",
            )
        )
    bodies = {section.key: section.body for section in report.sections}
    for section in spec.sections:
        body = bodies.get(section.key, "")
        if section.required and not body.strip():
            items.append(
                ReadinessItem(
                    key=section.key,
                    target="section",
                    ok=False,
                    message=f"{section.heading} is empty",
                )
            )
        elif (
            section.max_length is not None and browser_length(body) > section.max_length
        ):
            items.append(
                ReadinessItem(
                    key=section.key,
                    target="section",
                    ok=False,
                    message=f"{section.heading} exceeds {section.max_length:,} characters",
                )
            )
    return items


def limit_enforcement(report: Report) -> str:
    """The report's own choice, else its template's; advisory without a template."""

    if report.limit_enforcement is not None:
        return report.limit_enforcement
    spec = report.template_snapshot
    return spec.limit_enforcement if spec is not None else "advisory"


def blocking_items(report: Report) -> list[ReadinessItem]:
    """Checks that block sign-off; none when the report's limits are advisory."""

    if limit_enforcement(report) == "advisory":
        return []
    return [item for item in readiness(report) if not item.ok]


def over_maximum(report: Report) -> list[str]:
    """Fields and sections longer than their maximum (minimums wait for sign-off)."""

    spec = report.template_snapshot
    if spec is None:
        return []
    problems: list[str] = []
    assembled = assemble(report)
    for field in spec.fields:
        if field.max_length is None or field.kind not in {
            ReportFieldKind.TEXT,
            ReportFieldKind.TEXTAREA,
        }:
            continue
        if field.assembled_from_sections or field.key in assembled:
            value: Any = assembled.get(field.key, "")
        else:
            value = _field_value(report, field)
        if isinstance(value, str) and browser_length(value) > field.max_length:
            problems.append(
                f"{field.label} is {browser_length(value):,} characters; "
                f"the limit is {field.max_length:,}"
            )
    bodies = {section.key: section.body for section in report.sections}
    for section in spec.sections:
        body = bodies.get(section.key, "")
        if section.max_length is not None and browser_length(body) > section.max_length:
            problems.append(
                f"{section.heading} is {browser_length(body):,} characters; "
                f"the limit is {section.max_length:,}"
            )
    return problems


def check_strict_limits(report: Report) -> None:
    """Refuse a strict report change that leaves text over a maximum."""

    if limit_enforcement(report) != "strict":
        return
    problems = over_maximum(report)
    if problems:
        raise ValueError(
            "this report enforces its limits strictly: " + "; ".join(problems[:5])
        )


def _clip(value: Any, limit: int = _TEXT_LIMIT) -> Any:
    if isinstance(value, str):
        return value if len(value) <= limit else value[: limit - 1] + "…"
    if isinstance(value, list):
        return [_clip(item, limit) for item in value[:50]]
    if isinstance(value, dict):
        return {key: _clip(item, limit) for key, item in list(value.items())[:50]}
    return value


async def goal_context(store: NebulaStore, report: Report) -> dict[str, Any]:
    """Bounded context from each linked goal: plan, outcome and agent reports."""

    goals: list[dict[str, Any]] = []
    for session_id in report.goal_session_ids:
        try:
            session = await store.get(ChatSession, session_id)
        except NotFoundError:
            goals.append({"session_id": session_id, "missing": True})
            continue
        if session.engagement_id != report.engagement_id:
            continue
        found = await store.find_entities(
            ChatGoal,
            {"session_id": session_id},
            engagement_id=report.engagement_id,
            newest_first=True,
            limit=1,
        )
        entry: dict[str, Any] = {
            "session_id": session_id,
            "title": session.title,
        }
        if not found:
            entry["goal"] = None
            goals.append(entry)
            continue
        goal = found[0]
        entry["goal"] = {
            "goal_id": goal.id,
            "objective": _clip(goal.objective),
            "status": goal.status.value,
            "completion_criteria": _clip(goal.completion_criteria),
            "plan": _clip(goal.plan),
            "active_plan_index": goal.active_plan_index,
            "blocked_reason": goal.blocked_reason,
            "completion_summary": _clip(goal.completion_summary),
            "completion_evidence": _clip(goal.completion_evidence[:20], 1000),
        }
        reports = await store.find_entities(
            ButlerAgentReport,
            {"goal_id": goal.id},
            engagement_id=report.engagement_id,
            newest_first=True,
            limit=GOAL_REPORT_LIMIT,
        )
        entry["agent_reports"] = [
            {
                "report_id": item.id,
                "type": item.report_type,
                "actor": item.actor_role,
                "session_id": item.session_id,
                "reported_at": item.reported_at.isoformat(),
                "details": _clip(item.details, 2000),
                "evidence_refs": item.evidence_refs,
            }
            for item in reports
        ]
        goals.append(entry)
    return {
        "report_id": report.id,
        "revision": report.revision,
        "goals": goals,
        "instructions": (
            "Draft only from these goals. Cite the agent report, evidence or "
            "goal outcome each claim comes from. Mark unknown facts "
            "[Not provided]; never invent versions, builds, devices or impact."
        ),
    }


def _target_text(report: Report, edit: ReportProposedEdit) -> str:
    if edit.section_key is not None:
        for section in report.sections:
            if section.key == edit.section_key:
                return section.body
        spec = report.template_snapshot
        if spec is not None and any(s.key == edit.section_key for s in spec.sections):
            return ""
        raise ValueError(f"report has no section {edit.section_key}")
    spec = report.template_snapshot
    field = (
        next((item for item in spec.fields if item.key == edit.field_key), None)
        if spec is not None
        else None
    )
    if field is None:
        raise ValueError(f"report has no field {edit.field_key}")
    if (
        field.locked
        or field.kind
        not in {
            ReportFieldKind.TEXT,
            ReportFieldKind.TEXTAREA,
        }
        or field.assembled_from_sections
    ):
        raise ValueError(f"{field.label} cannot take a text edit")
    value = report.field_values.get(field.key, field.default or "")
    return value if isinstance(value, str) else ""


def _repeats(text: str, original: str) -> bool:
    """Whether ``original`` marks more than one place in ``text``."""

    return text.find(original) != text.rfind(original)


def _fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


async def propose_edit(
    store: NebulaStore,
    report_id: str,
    *,
    engagement_id: str,
    section_key: str | None,
    field_key: str | None,
    original: str,
    proposed: str,
    request: str = "",
    sources: list[str] | None = None,
    created_by: str = "butler",
) -> tuple[Report, ReportProposedEdit]:
    report = await store.get(Report, report_id)
    if report.engagement_id != engagement_id:
        raise ValueError("report is outside the selected project")
    if report.status == ReportStatus.FINAL:
        raise ValueError("final reports are immutable; create a new draft")
    edit = ReportProposedEdit(
        section_key=section_key,
        field_key=field_key,
        original=original,
        proposed=proposed,
        request=request,
        sources=sources or [],
        created_by=created_by,
        base_revision=report.revision,
    )
    text = _target_text(report, edit)
    if original and original not in text:
        raise ValueError(
            "the selected text is no longer in that part of the report; read it again"
        )
    if original and _repeats(text, original):
        raise ValueError(
            "the text to replace appears more than once in that part of the report; "
            "include more of the surrounding text in original, and repeat it in "
            "proposed, so original matches only the place to change"
        )
    if not original:
        edit = edit.model_copy(update={"target_sha256": _fingerprint(text)})
    changed = text.replace(original, proposed, 1) if original else proposed
    if changed == text:
        raise ValueError("the proposed text is identical to the current text")
    if limit_enforcement(report) == "strict":
        check_strict_limits(_with_text(report, edit, changed))
    kept = [
        item
        for item in report.proposed_edits
        if not (
            item.section_key == edit.section_key
            and item.field_key == edit.field_key
            and item.original == edit.original
        )
    ]
    if len(kept) >= 100:
        raise ValueError("resolve some proposed edits before adding more")
    updated = await store.update(
        Report,
        report.id,
        {"proposed_edits": [item.model_dump(mode="json") for item in [*kept, edit]]},
        expected_revision=report.revision,
    )
    return updated, edit


async def resolve_edit(
    store: NebulaStore,
    report_id: str,
    edit_id: str,
    *,
    accept: bool,
    expected_revision: int,
    proposed: str | None = None,
) -> Report:
    """Apply (accept) or drop (reject) one proposed edit at an exact revision.

    ``proposed`` lets the operator adjust the text before accepting it.
    """

    report = await store.get(Report, report_id)
    if report.revision != expected_revision:
        raise ConflictError("report changed; reload it before resolving the edit")
    edit = next((item for item in report.proposed_edits if item.id == edit_id), None)
    if edit is None:
        raise NotFoundError(f"proposed edit not found: {edit_id}")
    remaining = [item for item in report.proposed_edits if item.id != edit_id]
    changes: dict[str, Any] = {
        "proposed_edits": [item.model_dump(mode="json") for item in remaining]
    }
    if accept:
        if report.status == ReportStatus.FINAL:
            raise ValueError("final reports are immutable; create a new draft")
        replacement = edit.proposed if proposed is None else proposed
        current = _target_text(report, edit)
        if edit.original:
            if edit.original not in current:
                raise ConflictError(
                    "the text this edit replaces has changed; reject it and ask again"
                )
            if _repeats(current, edit.original):
                raise ConflictError(
                    "the text this edit replaces appears more than once in that "
                    "part of the report; reject it and ask again"
                )
            updated_text = current.replace(edit.original, replacement, 1)
        else:
            if edit.target_sha256 not in {None, _fingerprint(current)}:
                raise ConflictError(
                    "this part of the report changed after the edit that replaces "
                    "all of it was proposed; reject it and ask again"
                )
            updated_text = replacement
        if edit.section_key is not None:
            spec = report.template_snapshot
            headings = {s.key: s.heading for s in spec.sections} if spec else {}
            sections = [section.model_dump(mode="json") for section in report.sections]
            for section in sections:
                if section["key"] == edit.section_key:
                    section["body"] = updated_text
                    break
            else:
                sections.append(
                    {
                        "key": edit.section_key,
                        "heading": headings.get(edit.section_key, edit.section_key),
                        "body": updated_text,
                    }
                )
            changes["sections"] = sections
        else:
            assert edit.field_key is not None
            changes["field_values"] = {
                **report.field_values,
                edit.field_key: updated_text,
            }
    if accept:
        candidate = Report.model_validate(report.model_dump(mode="json") | changes)
        check_strict_limits(candidate)
    return await store.update(
        Report, report.id, changes, expected_revision=report.revision
    )


def _with_text(report: Report, edit: ReportProposedEdit, text: str) -> Report:
    """The report as it would read with ``text`` in the edit's target."""

    payload = report.model_dump(mode="json")
    if edit.section_key is not None:
        sections = payload["sections"]
        for section in sections:
            if section["key"] == edit.section_key:
                section["body"] = text
                break
        else:
            sections.append(
                {"key": edit.section_key, "heading": edit.section_key, "body": text}
            )
    else:
        payload["field_values"] = {**payload["field_values"], edit.field_key: text}
    return Report.model_validate(payload)
