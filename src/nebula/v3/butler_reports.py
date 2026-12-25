"""Project-bound report discovery and interactive browser handoffs."""

from __future__ import annotations

from .async_utils import call_async

from typing import Any
from uuid import uuid4

from . import report_workspace
from .domain import (
    Engagement,
    Finding,
    Observation,
    Report,
    ReportRender,
    ReportStatus,
    ReportTemplate,
    RiskClass,
)
from .relations import ResourceRelationService
from .storage import NebulaStore
from .read_workers import read_in_worker
from .tools import AnalysisTool, IdempotencyBehavior, ToolSpec


_ID = {"type": "string", "minLength": 1, "maxLength": 200}
_REVISION = {"type": "integer", "minimum": 1}
_PAGE = {"type": "integer", "minimum": 0, "maximum": 1000000}
_SUMMARY_OFFSET = {"type": "integer", "minimum": 0, "maximum": 100000}
_NOTE_OFFSET = {"type": "integer", "minimum": 0, "maximum": 100000}
_TITLE = {"type": "string", "minLength": 1, "maxLength": 500}
_SUMMARY = {"type": "string", "maxLength": 100000}
_INSTRUCTION = {"type": "string", "minLength": 1, "maxLength": 4000}
_REFERENCES = {"type": "array", "items": _ID, "maxItems": 500, "uniqueItems": True}
_GOALS = {"type": "array", "items": _ID, "maxItems": 20, "uniqueItems": True}
_KEY = {"type": "string", "pattern": "^[A-Za-z][A-Za-z0-9_]{0,63}$"}
_FIELD_VALUES = {
    "type": "object",
    "maxProperties": 100,
    "additionalProperties": {
        "anyOf": [
            {"type": "string", "maxLength": 100000},
            {"type": "boolean"},
            {
                "type": "array",
                "items": {"type": "string", "maxLength": 500},
                "maxItems": 100,
            },
        ]
    },
}
_SECTION_CHUNK = 8000


def _schema(properties: dict[str, Any], *required: str) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


_REPORT = _schema({"report_id": _ID, "summary_offset": _SUMMARY_OFFSET}, "report_id")
_CURRENT = _schema(
    {"report_id": _ID, "expected_revision": _REVISION},
    "report_id",
    "expected_revision",
)
_SOURCE_NOTE = _schema(
    {"observation_id": _ID, "body_offset": _NOTE_OFFSET}, "observation_id"
)
_TRANSFORM_NOTE = _schema(
    {
        "report_id": _ID,
        "expected_revision": _REVISION,
        "observation_id": _ID,
        "expected_source_revision": _REVISION,
        "instruction": _INSTRUCTION,
    },
    "report_id",
    "expected_revision",
    "observation_id",
    "expected_source_revision",
    "instruction",
)
_CREATE = _schema(
    {
        "title": _TITLE,
        "executive_summary": _SUMMARY,
        "finding_ids": _REFERENCES,
        "observation_ids": _REFERENCES,
        "template_id": _ID,
        "goal_session_ids": _GOALS,
    },
    "title",
)
_SECTION = _schema(
    {"report_id": _ID, "section_key": _KEY, "body_offset": _NOTE_OFFSET},
    "report_id",
    "section_key",
)
_PROPOSE = _schema(
    {
        "report_id": _ID,
        "expected_revision": _REVISION,
        "section_key": _KEY,
        "field_key": _KEY,
        "original": {"type": "string", "maxLength": 20000},
        "proposed": {"type": "string", "maxLength": 100000},
        "request": {"type": "string", "maxLength": 4000},
        "sources": {
            "type": "array",
            "items": {"type": "string", "minLength": 1, "maxLength": 500},
            "maxItems": 50,
        },
    },
    "report_id",
    "expected_revision",
    "proposed",
)
_UPDATE = _schema(
    {
        "report_id": _ID,
        "expected_revision": _REVISION,
        "title": _TITLE,
        "status": {"type": "string", "enum": ["draft", "review"]},
        "executive_summary": _SUMMARY,
        "finding_ids": _REFERENCES,
        "observation_ids": _REFERENCES,
        "goal_session_ids": _GOALS,
        "field_values": _FIELD_VALUES,
    },
    "report_id",
    "expected_revision",
)


class ButlerReports:
    """Prepare actions without allowing the model to bypass Core's report API."""

    def __init__(self, store: NebulaStore, project_id: str) -> None:
        self.store = store
        self.project_id = project_id
        self.relations = ResourceRelationService(store)

    @staticmethod
    def _summary(report: Report) -> dict[str, Any]:
        return {
            "report_id": report.id,
            "title": report.title,
            "status": report.status.value,
            "revision": report.revision,
            "finding_count": len(report.finding_ids),
            "note_count": len(report.observation_ids),
            "template": (
                report.template_snapshot.name if report.template_snapshot else None
            ),
            "goal_session_ids": report.goal_session_ids,
            "proposed_edit_count": len(report.proposed_edits),
            "url": f"/projects/{report.engagement_id}/reports/{report.id}",
        }

    async def _project_report(self, report: Report) -> Report:
        projected = await self.relations.project_legacy(report)
        assert isinstance(projected, Report)
        return projected

    async def _report(self, report_id: str) -> Report:
        report = await self.store.get(Report, report_id)
        if report.engagement_id != self.project_id:
            raise ValueError("report is outside the selected project")
        return await self._project_report(report)

    async def _current(self, arguments: dict[str, Any]) -> Report:
        report = await self._report(arguments["report_id"])
        if report.revision != arguments["expected_revision"]:
            raise ValueError("report changed; read its current revision before acting")
        return report

    async def _note(self, observation_id: str) -> Observation:
        note = await self.store.get(Observation, observation_id)
        if note.engagement_id != self.project_id:
            raise ValueError("note is outside the selected project")
        return note

    async def _references(self, changes: dict[str, Any]) -> None:
        for field in ("finding_ids", "observation_ids"):
            for entity_id in changes.get(field, []):
                entity: Finding | Observation
                if field == "finding_ids":
                    entity = await self.store.get(Finding, entity_id)
                else:
                    entity = await self.store.get(Observation, entity_id)
                if entity.engagement_id != self.project_id:
                    raise ValueError(
                        f"{field} includes an item outside the selected project"
                    )

    async def list_reports(self, arguments: dict[str, Any]) -> dict[str, Any]:
        offset = arguments.get("offset", 0)
        rows = await self.store.list_entities(
            Report, engagement_id=self.project_id, offset=offset, limit=51
        )
        return {
            "reports": [
                self._summary((await self._project_report(item))) for item in rows[:50]
            ],
            "next_offset": offset + 50 if len(rows) > 50 else None,
        }

    async def sources(self, arguments: dict[str, Any]) -> dict[str, Any]:
        kind = arguments["kind"]
        offset = arguments.get("offset", 0)
        rows: list[Finding | Observation] = []
        if kind == "finding":
            rows.extend(
                (
                    await self.store.list_entities(
                        Finding, engagement_id=self.project_id, offset=offset, limit=51
                    )
                )
            )
        else:
            rows.extend(
                (
                    await self.store.list_entities(
                        Observation,
                        engagement_id=self.project_id,
                        offset=offset,
                        limit=51,
                    )
                )
            )
        return {
            "kind": kind,
            "items": [
                {
                    "id": item.id,
                    "title": item.title,
                    "revision": item.revision,
                    **(
                        {"status": item.status.value}
                        if isinstance(item, Finding)
                        else {}
                    ),
                }
                for item in rows[:50]
            ],
            "next_offset": offset + 50 if len(rows) > 50 else None,
        }

    async def detail(self, arguments: dict[str, Any]) -> dict[str, Any]:
        report = await self._report(arguments["report_id"])
        offset = arguments.get("summary_offset", 0)
        summary = report.executive_summary
        end = min(offset + 8000, len(summary))
        return {
            **self._summary(report),
            "executive_summary": summary[offset:end],
            "summary_offset": offset,
            "next_summary_offset": end if end < len(summary) else None,
            "finding_ids": report.finding_ids,
            "observation_ids": report.observation_ids,
            "transformed_note_ids": [
                item.observation_id for item in report.note_transforms
            ],
            "signed_off_by": report.signed_off_by,
            "signed_off_at": (
                report.signed_off_at.isoformat() if report.signed_off_at else None
            ),
            **self._template_detail(report),
        }

    @staticmethod
    def _template_detail(report: Report) -> dict[str, Any]:
        spec = report.template_snapshot
        if spec is None:
            return {}
        bodies = {section.key: section.body for section in report.sections}
        return {
            "template": {
                "name": spec.name,
                "version": spec.version,
                "fields": [
                    {
                        "key": field.key,
                        "label": field.label,
                        "kind": field.kind.value,
                        "required": field.required,
                        "min_length": field.min_length,
                        "max_length": field.max_length,
                        "locked": field.locked,
                        "assembled_from_sections": field.assembled_from_sections,
                        "help": field.help,
                        "options_depend_on": (
                            field.options_by.field if field.options_by else None
                        ),
                        "option_count": len(field.options),
                    }
                    for field in spec.fields
                ],
            },
            "field_values": report.field_values,
            "sections": [
                {
                    "key": section.key,
                    "heading": section.heading,
                    "guidance": section.guidance,
                    "required": section.required,
                    "length": len(bodies.get(section.key, "")),
                    "preview": bodies.get(section.key, "")[:400],
                }
                for section in spec.sections
            ],
            "proposed_edits": [
                {
                    "id": edit.id,
                    "section_key": edit.section_key,
                    "field_key": edit.field_key,
                    "request": edit.request,
                }
                for edit in report.proposed_edits
            ],
            "readiness": [
                item.model_dump(mode="json")
                for item in report_workspace.readiness(report)
                if not item.ok
            ],
            # advisory: shown only; sign_off: must pass before sign-off;
            # strict: no saved or proposed text may exceed a maximum.
            "limit_enforcement": report_workspace.limit_enforcement(report),
        }

    async def section(self, arguments: dict[str, Any]) -> dict[str, Any]:
        report = await self._report(arguments["report_id"])
        key = arguments["section_key"]
        section = next((item for item in report.sections if item.key == key), None)
        if section is None:
            raise ValueError(f"report has no section {key}")
        offset = arguments.get("body_offset", 0)
        end = min(offset + _SECTION_CHUNK, len(section.body))
        return {
            "report_id": report.id,
            "revision": report.revision,
            "section_key": key,
            "heading": section.heading,
            "body": section.body[offset:end],
            "body_offset": offset,
            "next_body_offset": end if end < len(section.body) else None,
        }

    async def templates(self, arguments: dict[str, Any]) -> dict[str, Any]:
        rows = await self.store.list_entities(
            ReportTemplate, engagement_id=self.project_id, limit=100
        )
        return {
            "templates": [
                {
                    "template_id": item.id,
                    "name": item.spec.name,
                    "version": item.spec.version,
                    "is_default": item.is_default,
                    "fields": [field.key for field in item.spec.fields],
                    "sections": [section.key for section in item.spec.sections],
                }
                for item in rows
            ]
        }

    async def goal_context(self, arguments: dict[str, Any]) -> dict[str, Any]:
        report = await self._report(arguments["report_id"])
        if not report.goal_session_ids:
            raise ValueError(
                "this report has no linked goals; ask the operator to link one"
            )
        return await report_workspace.goal_context(self.store, report)

    async def propose_edit(self, arguments: dict[str, Any]) -> dict[str, Any]:
        report = await self._current(arguments)
        updated, edit = await report_workspace.propose_edit(
            self.store,
            report.id,
            engagement_id=self.project_id,
            section_key=arguments.get("section_key"),
            field_key=arguments.get("field_key"),
            original=arguments.get("original", ""),
            proposed=arguments["proposed"],
            request=arguments.get("request", ""),
            sources=arguments.get("sources", []),
        )
        return {
            "state": "proposed",
            "report_id": updated.id,
            "revision": updated.revision,
            "edit_id": edit.id,
            "note": (
                "Saved as a proposal. The report text changes only when the "
                "operator accepts it in Reports."
            ),
        }

    async def source_note(self, arguments: dict[str, Any]) -> dict[str, Any]:
        note = await self._note(arguments["observation_id"])
        offset = arguments.get("body_offset", 0)
        end = min(offset + 8000, len(note.body))
        return {
            "observation_id": note.id,
            "title": note.title,
            "revision": note.revision,
            "body": note.body[offset:end],
            "body_offset": offset,
            "next_body_offset": end if end < len(note.body) else None,
        }

    async def create(self, arguments: dict[str, Any]) -> dict[str, Any]:
        title = arguments["title"].strip()
        if not title:
            raise ValueError("report title cannot be blank")
        findings = arguments.get("finding_ids")
        if findings is None and "template_id" in arguments:
            findings = []
        if findings is None:
            findings = []
            offset = 0
            while True:
                batch = await self.store.list_entities(
                    Finding, engagement_id=self.project_id, offset=offset, limit=1000
                )
                findings.extend(
                    finding.id
                    for finding in batch
                    if finding.status.value in {"validated", "confirmed"}
                )
                if len(findings) > 500:
                    raise ValueError("choose at most 500 findings for the report")
                if len(batch) < 1000:
                    break
                offset += len(batch)
        changes = {
            "title": title,
            "executive_summary": arguments.get("executive_summary", ""),
            "finding_ids": findings,
            "observation_ids": arguments.get("observation_ids", []),
        }
        if "template_id" in arguments:
            template = await self.store.get(ReportTemplate, arguments["template_id"])
            if template.engagement_id != self.project_id:
                raise ValueError("report template is outside the selected project")
            changes["template_id"] = template.id
        if "goal_session_ids" in arguments:
            changes["goal_session_ids"] = arguments["goal_session_ids"]
        (await self._references(changes))
        return self._pending(
            {
                "kind": "report_create",
                "project_id": self.project_id,
                "report_id": str(uuid4()),
                **changes,
            }
        )

    async def update(self, arguments: dict[str, Any]) -> dict[str, Any]:
        report = await self._current(arguments)
        if report.status == ReportStatus.FINAL:
            raise ValueError("final reports are immutable; create a new draft")
        changes = {
            field: arguments[field]
            for field in (
                "title",
                "status",
                "executive_summary",
                "finding_ids",
                "observation_ids",
                "goal_session_ids",
                "field_values",
            )
            if field in arguments
        }
        if not changes:
            raise ValueError("provide at least one report field to change")
        if "title" in changes:
            changes["title"] = changes["title"].strip()
            if not changes["title"]:
                raise ValueError("report title cannot be blank")
        if "field_values" in changes:
            changes["field_values"] = self._merged_values(
                report, changes["field_values"]
            )
        (await self._references(changes))
        return self._pending(
            {
                "kind": "report_update",
                "project_id": self.project_id,
                "report_id": report.id,
                "expected_revision": report.revision,
                **changes,
            }
        )

    @staticmethod
    def _merged_values(report: Report, values: dict[str, Any]) -> dict[str, Any]:
        """Choice values only; prose goes through propose_edit for review."""

        spec = report.template_snapshot
        if spec is None:
            raise ValueError("only template reports have form values")
        fields = {field.key: field for field in spec.fields}
        for key in values:
            field = fields.get(key)
            if field is None:
                raise ValueError(f"the template has no field {key}")
            if field.locked:
                raise ValueError(f"{field.label} is fixed by the template")
            if field.kind.value in {"text", "textarea"}:
                raise ValueError(
                    f"propose a change to {field.label} with nebula.reports.propose_edit"
                )
        merged = {**report.field_values, **values}
        candidate = report.model_copy(update={"field_values": merged})
        for item in report_workspace.readiness(candidate):
            if item.key in values and not item.ok and "allowed choice" in item.message:
                raise ValueError(item.message)
        return merged

    async def transform_note(self, arguments: dict[str, Any]) -> dict[str, Any]:
        report = await self._current(arguments)
        if report.status == ReportStatus.FINAL:
            raise ValueError("final reports are immutable; create a new draft")
        note = await self._note(arguments["observation_id"])
        if note.id not in report.observation_ids:
            raise ValueError("select the note in this report before transforming it")
        if note.revision != arguments["expected_source_revision"]:
            raise ValueError(
                "source note changed; read its current revision before acting"
            )
        if not note.body.strip():
            raise ValueError("source note has no body to transform")
        instruction = arguments["instruction"].strip()
        if not instruction:
            raise ValueError("provide an instruction for the report section")
        return self._pending(
            {
                "kind": "report_transform_note",
                "project_id": self.project_id,
                "report_id": report.id,
                "expected_revision": report.revision,
                "observation_id": note.id,
                "expected_source_revision": note.revision,
                "instruction": instruction,
            }
        )

    async def signoff(self, arguments: dict[str, Any]) -> dict[str, Any]:
        report = await self._current(arguments)
        if report.status != ReportStatus.REVIEW:
            raise ValueError("save a report in review before requesting signoff")
        return self._pending(
            {
                "kind": "report_signoff",
                "project_id": self.project_id,
                "report_id": report.id,
                "expected_revision": report.revision,
            }
        )

    async def delete(self, arguments: dict[str, Any]) -> dict[str, Any]:
        report = await self._current(arguments)
        if report.status == ReportStatus.FINAL:
            raise ValueError("a signed final report cannot be deleted")
        if await self.store.find_entities(
            ReportRender,
            {"report_id": report.id},
            engagement_id=self.project_id,
            limit=1,
        ):
            raise ValueError("a report with a saved PDF render cannot be deleted")
        return self._pending(
            {
                "kind": "report_delete",
                "project_id": self.project_id,
                "report_id": report.id,
                "expected_revision": report.revision,
                "title": report.title,
            }
        )

    async def export_pdf(self, arguments: dict[str, Any]) -> dict[str, Any]:
        report = await self._current(arguments)
        return self._pending(
            {
                "kind": "report_export_pdf",
                "project_id": self.project_id,
                "report_id": report.id,
                "expected_revision": report.revision,
            }
        )

    async def export_bundle(self, arguments: dict[str, Any]) -> dict[str, Any]:
        project = await self.store.get(Engagement, self.project_id)
        if project.revision != arguments["expected_project_revision"]:
            raise ValueError("project changed; read its current revision before export")
        return self._pending(
            {
                "kind": "report_export_bundle",
                "project_id": self.project_id,
                "expected_project_revision": project.revision,
            }
        )

    @staticmethod
    def _pending(action: dict[str, Any]) -> dict[str, Any]:
        return {"state": "pending_browser_apply", "client_action": action}

    def actions(self) -> list[AnalysisTool]:
        operations = (
            (
                "nebula.reports.list",
                "Page saved reports in the selected project.",
                _schema({"offset": _PAGE}),
                RiskClass.LOCAL_READ,
                self.list_reports,
            ),
            (
                "nebula.reports.sources",
                "Page exact project findings or notes before selecting report references.",
                _schema(
                    {
                        "kind": {"type": "string", "enum": ["finding", "note"]},
                        "offset": _PAGE,
                    },
                    "kind",
                ),
                RiskClass.LOCAL_READ,
                self.sources,
            ),
            (
                "nebula.reports.detail",
                "Read an exact report, its current revision, selected references and paged executive summary.",
                _REPORT,
                RiskClass.LOCAL_READ,
                self.detail,
            ),
            (
                "nebula.reports.templates",
                "List the selected project's report templates: their form fields and prose sections.",
                _schema({}),
                RiskClass.LOCAL_READ,
                self.templates,
            ),
            (
                "nebula.reports.section",
                "Read one section of a template report in bounded chunks, with the report's current revision.",
                _SECTION,
                RiskClass.LOCAL_READ,
                self.section,
            ),
            (
                "nebula.reports.goal_context",
                "Read the goals linked to a report: objective, criteria, plan, outcome, completion evidence and the latest main-agent and subagent progress reports. Draft report text only from this context; cite where each claim comes from and write [Not provided] for unknown facts.",
                _REPORT,
                RiskClass.LOCAL_READ,
                self.goal_context,
            ),
            (
                "nebula.reports.propose_edit",
                "Propose replacement text for one report section (section_key) or one text form value (field_key) at the report's current revision. original is the exact text to replace and must match only one place in that part: when the operator's highlighted selection appears more than once, include enough of the text around it in original and repeat that text in proposed. Leave original empty to replace the whole section or value, e.g. to draft an empty section. Respect the template's length limits; when nebula.reports.detail says limit_enforcement is strict, Core refuses a proposal that leaves text over a maximum. Core saves a proposal only; the report changes when the operator accepts it. Use this instead of nebula.reports.update for any prose change.",
                _PROPOSE,
                RiskClass.WORKSPACE_WRITE,
                self.propose_edit,
            ),
            (
                "nebula.reports.source_note",
                "Read one selected-project note and its current revision in bounded chunks before requesting a report section transform. Project note content may be sensitive; do not send it to a cloud runtime without the operator's confirmation.",
                _SOURCE_NOTE,
                RiskClass.LOCAL_READ,
                self.source_note,
            ),
            (
                "nebula.reports.create",
                "Create a draft report through the requesting browser and Core validation after an explicit operator request. With template_id, Core copies the template and seeds its sections; link the goals the report is about with goal_session_ids. Without a template, omitted finding IDs default to validated and confirmed project findings. Inspect reports after an uncertain response before retrying.",
                _CREATE,
                RiskClass.WORKSPACE_WRITE,
                self.create,
            ),
            (
                "nebula.reports.update",
                "Edit a non-final report through the requesting browser with its current revision; Core validates project references and reads back the saved fields. field_values sets choice fields (select, radio, checkbox, files) of a template report; change prose with nebula.reports.propose_edit.",
                _UPDATE,
                RiskClass.WORKSPACE_WRITE,
                self.update,
            ),
            (
                "nebula.reports.transform_note",
                "Prepare an AI report-section transformation for a linked project note at exact report and source revisions. The requesting browser selects a permitted writing runtime, obtains cloud consent when needed, and lets the operator edit the draft before saving it. Butler sees only the saved Core result after review.",
                _TRANSFORM_NOTE,
                RiskClass.WORKSPACE_WRITE,
                self.transform_note,
            ),
            (
                "nebula.reports.signoff",
                "Open the exact review report's existing signoff form. The operator must personally choose identity and attest; this action does not finalize the report.",
                _CURRENT,
                RiskClass.WORKSPACE_WRITE,
                self.signoff,
            ),
            (
                "nebula.reports.delete",
                "Ask the requesting browser to confirm permanent deletion of an exact non-final, unrendered report at its current revision. Core retains the source findings and notes; signed final reports and reports with a saved PDF render cannot be deleted. After an uncertain response, inspect the exact report before retrying.",
                _CURRENT,
                RiskClass.WORKSPACE_WRITE,
                self.delete,
            ),
            (
                "nebula.reports.export_pdf",
                "Render an exact saved report revision and start a PDF download on the requesting device. Butler receives no PDF bytes.",
                _CURRENT,
                RiskClass.WORKSPACE_WRITE,
                self.export_pdf,
            ),
            (
                "nebula.reports.export_bundle",
                "Ask the requesting browser to confirm a sensitive full-project bundle export at the current project revision. Butler receives no bundle bytes.",
                _schema(
                    {"expected_project_revision": _REVISION},
                    "expected_project_revision",
                ),
                RiskClass.WORKSPACE_WRITE,
                self.export_bundle,
            ),
        )
        plugins: list[AnalysisTool] = []
        for name, description, schema, risk, handler in operations:

            async def run(
                arguments: dict[str, Any],
                *,
                selected_handler: Any = handler,
                selected_read: bool = risk == RiskClass.LOCAL_READ,
            ) -> dict[str, Any]:
                if selected_read:
                    return await read_in_worker(selected_handler, arguments)
                return await call_async(selected_handler, arguments)

            plugins.append(
                AnalysisTool(
                    ToolSpec(
                        name=name,
                        description=description,
                        input_schema=schema,
                        output_schema={"type": "object", "additionalProperties": True},
                        risk_class=risk,
                        idempotency=(
                            IdempotencyBehavior.SAFE
                            if risk == RiskClass.LOCAL_READ
                            else IdempotencyBehavior.NON_IDEMPOTENT
                        ),
                    ),
                    run,
                )
            )
        return plugins
