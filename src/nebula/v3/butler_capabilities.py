"""Small, project-bound capability surface for Butler's provider and harness turns.

The full product actions stay in Core. Only discovery and two invocation tools
are advertised to a model; the exact action schema is returned on demand.
"""

from __future__ import annotations

import asyncio
import re
import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Protocol
from uuid import uuid4

from jsonschema import Draft202012Validator, ValidationError

from .stored_entities import decode_stored
from .domain import (
    Approval,
    ApprovalStatus,
    ChatMessage,
    ChatGoal,
    ChatRole,
    ChatSession,
    ChatTurn,
    Engagement,
    EngagementStatus,
    ButlerAuthorityPolicy,
    ButlerRecoveryCase,
    RiskClass,
    message_is_replaced,
    utc_now,
)
from .butler_monitors import MONITOR_ACTION_NAMES
from .execution_scope import observer_reads
from .runtime_butler_actions import ButlerAction, butler_work_changes
from .settings_assistant_tools import provider_plugins
from .storage import NotFoundError
from .tools import (
    AnalysisTool,
    CapabilityInputError,
    GuidedToolError,
    IdempotencyBehavior,
    ToolSpec,
)

if TYPE_CHECKING:
    from .control_assistant_work import ControlAssistantWork
    from .container_terminal import ContainerTerminalService
    from .storage import NebulaStore, StoreTransaction
    from .workspace import WorkspaceService


_SEARCH_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "maxLength": 200},
        "offset": {"type": "integer", "minimum": 0, "maximum": 1000},
    },
    "additionalProperties": False,
}
_DESCRIBE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"operation": {"type": "string", "minLength": 1, "maxLength": 128}},
    "required": ["operation"],
    "additionalProperties": False,
}
_INVOKE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "operation": {"type": "string", "minLength": 1, "maxLength": 128},
        "arguments": {"type": "object"},
    },
    "required": ["operation", "arguments"],
    "additionalProperties": False,
}
_BROWSER_ACTIONS = frozenset(
    {
        "nebula.navigate.open",
        "nebula.settings.open",
        "nebula.settings.set_device_theme",
        "nebula.settings.set_project_mode",
        "nebula.settings.set_project_scope",
        "nebula.sources.add",
        "nebula.sources.download",
        "nebula.sources.reindex",
        "nebula.sources.remove",
        "nebula.data.delete_result",
        "nebula.inspect.download_artifact",
        "nebula.settings.headless_session",
        "nebula.chats.export",
        "nebula.storage.enroll",
        "nebula.storage.rotate",
        "nebula.storage.revoke",
        "nebula.storage.configure_reporting",
        "nebula.storage.edit_callbacks",
        "nebula.devices.pair",
        "nebula.devices.revoke",
        "nebula.credentials.create",
        "nebula.credentials.delete",
        "nebula.providers.attach_credential",
        "nebula.harnesses.attach_credential",
        "nebula.mcp.attach_credential",
        "nebula.notes.create",
        "nebula.notes.update",
        "nebula.notes.delete",
        "nebula.diagnostics.export",
        "nebula.workspace.download_file",
        "nebula.library.add",
        "nebula.library.download",
        "nebula.library.reindex",
        "nebula.library.remove",
        "nebula.evidence.upload",
        "nebula.evidence.download",
        "nebula.reports.create",
        "nebula.reports.update",
        "nebula.reports.signoff",
        "nebula.reports.export_pdf",
        "nebula.reports.export_bundle",
        "nebula.terminal.stop",
    }
)
# Prepended to every nebula.work.* description in a Nebula-wide check.
_HOST_ONLY_PREFIX = (
    "Host project only ({}): in a Nebula-wide check this reads or changes "
    "only the project hosting the check. For every other Act project use the "
    "nebula.global.* tool with its project_id."
)
_BACKGROUND_CHANGES = frozenset(
    {
        "nebula.work.create_goal",
        "nebula.work.create_goal_conversation",
        "nebula.work.propose_goal_chat",
        "nebula.work.handoff_goal",
        "nebula.work.create_goal_child",
        "nebula.work.start_subagent",
        "nebula.work.update_subagent_goal",
        "nebula.work.stop_subagent",
        "nebula.work.stop_subagents",
        "nebula.work.stop_native_subagent",
        "nebula.work.queue_action",
        "nebula.work.create_schedule",
        "nebula.work.set_schedule",
        "nebula.work.require_plan",
        "nebula.work.start_chat",
        "nebula.work.stop_chat",
        "nebula.work.start_mission",
        "nebula.work.steer_mission",
        "nebula.work.stop_mission",
        "nebula.work.answer_question",
        "nebula.work.update_chat",
        "nebula.work.fork_chat",
        "nebula.work.delete_chat",
        "nebula.work.set_chat_settings",
        "nebula.work.set_assistant_defaults",
        "nebula.work.message_chat",
        "nebula.work.update_goal",
        "nebula.work.add_goal_note",
        "nebula.work.goal_action",
        "nebula.work.decide_approval",
        "nebula.work.retry_chat_turn",
        "nebula.work.retry_mission",
        "nebula.global.resume_project",
        "nebula.global.create_goal",
        "nebula.global.create_recovery_goal",
        "nebula.global.handoff_goal",
        "nebula.global.goal_action",
        "nebula.global.update_goal",
        "nebula.global.set_chat_settings",
        "nebula.global.set_assistant_defaults",
        "nebula.global.work_change",
        "nebula.global.record_goal_checks",
        "nebula.global.create_child_project",
    }
)
# The held-completion signal (butler_recovery.CLOSURE_REVIEW_SIGNAL, which
# imports this module).
CLOSURE_REVIEW_SIGNAL = "goal.completion_review_requested"
# Supervisor powers (butler_supervisor_policy). Registered only while the
# operator's kill switch NEBULA_BUTLER_SUPERVISOR_ENABLED is on; each tool also
# re-checks it on every call.
SUPERVISOR_ACTIONS = frozenset(
    {
        "nebula.supervisor.shell",
        "nebula.supervisor.signal",
        "nebula.supervisor.runner_control",
        "nebula.supervisor.repo_publish",
        "nebula.supervisor.github_pr",
        "nebula.supervisor.github_issue",
        "nebula.supervisor.run_gate",
        "nebula.supervisor.repo_audit",
        "nebula.supervisor.repo_restore",
        "nebula.supervisor.independent_review",
        "nebula.supervisor.hand_off_stage",
        "nebula.supervisor.hygiene_tick",
        "nebula.supervisor.must_do_resolve",
        "nebula.supervisor.must_do_waive",
        "nebula.supervisor.recover_stuck_turn",
        "nebula.supervisor.post_goal_note",
        "nebula.supervisor.probe",
        "nebula.supervisor.tmp_cleanup",
        "nebula.supervisor.log_writer_status",
        "nebula.supervisor.request_operator_action",
        "nebula.supervisor.list_operator_actions",
        "nebula.supervisor.close_operator_action",
        "nebula.supervisor.route_goal_runtime",
        "nebula.supervisor.core_api",
    }
)
_BACKGROUND_CHANGES = _BACKGROUND_CHANGES | SUPERVISOR_ACTIONS
# Supervisor tools that read and change one goal chat through the check's own
# project-fenced store, keyed by the argument naming that chat. In a
# Nebula-wide check hosted in another project they cannot see the goal.
_GOAL_SCOPED_SUPERVISOR: dict[str, str] = {
    "nebula.supervisor.post_goal_note": "session_id",
    "nebula.supervisor.route_goal_runtime": "session_id",
    "nebula.supervisor.independent_review": "session_id",
    "nebula.supervisor.hand_off_stage": "session_id",
    "nebula.supervisor.must_do_resolve": "session_id",
    "nebula.supervisor.must_do_waive": "session_id",
    "nebula.supervisor.recover_stuck_turn": "session_id",
    "nebula.supervisor.request_operator_action": "goal_session_id",
}
_GLOBAL_SUPERVISOR_ROUTES: dict[str, str] = {
    "nebula.supervisor.post_goal_note": (
        "Post the note with nebula.capabilities.change operation "
        "nebula.global.work_change, project_id from the roster and "
        "operation nebula.work.add_goal_note (session_id, text and an "
        "optional release_condition; there is no restart_turn there)."
    ),
}
_GLOBAL_SUPERVISOR_DEFAULT_ROUTE = (
    "This Nebula-wide check cannot run it for that project. Use the "
    "nebula.global.* tools that reach it (nebula.global.goal_action, "
    "nebula.global.update_goal, nebula.global.work_change), or leave it to a "
    "Butler chat in that project or to the operator and say so in the check."
)
# Supervisor tools that act on the host or through Core's public API rather
# than on the focus project's store. In unrestricted mode every Butler gets
# them, including the home observer and every background case, and they run
# where Butler is instead of being sent to the project's worker.
HOST_SUPERVISOR_ACTIONS = frozenset(
    {
        "nebula.supervisor.shell",
        "nebula.supervisor.signal",
        "nebula.supervisor.core_api",
    }
)
# The typed GitHub pull request and issue tools run the operator's configured
# scripts on the host. Background checks (goal monitors, event check-ins) get
# them while the kill switch is on, so a check that finds a PR to open, check
# or merge does not fall back to raw git credentials or gh.
CHECK_GITHUB_ACTIONS = frozenset(
    {
        "nebula.supervisor.github_pr",
        "nebula.supervisor.github_issue",
    }
)


def _unrestricted() -> bool:
    from .butler_supervisor_policy import load_policy

    try:
        return load_policy().unrestricted
    except ValueError:
        # diagnostic-expected: a malformed host allowlist keeps the tools off.
        return False


_CATEGORIES = (
    {
        "id": "inspect",
        "description": "Bounded conversation context, evidence and tool output; exact project execution history, cancellation and browser-owned original artifact downloads",
    },
    {
        "id": "data",
        "description": "Bounded saved Results and resource search, private conversation boundaries, Core metadata and Git inspection, operator/revision-bound guide progress and fixed templates",
    },
    {
        "id": "work",
        "description": "Project chats, main agents, subagents, missions, goals, queues, schedules, and approvals",
    },
    {
        "id": "memory",
        "description": "Butler preferences and verified lessons visible in this project",
    },
    {
        "id": "projects",
        "description": "Interactive operator project discovery, creation, rename, archive, restore, and deletion through the requesting browser",
    },
    {
        "id": "notebook",
        "description": "Project-scoped Notebook files, cells, package lookup, and existing run results under the current Notebook grant",
    },
    {
        "id": "workspace",
        "description": "Selected-project file listing, bounded text reads, hash-checked changes, exact Evidence preservation, and requesting-device downloads",
    },
    {
        "id": "library",
        "description": "Bounded shared Library item discovery and requesting-browser upload, download, reindex or removal",
    },
    {
        "id": "sources",
        "description": "Selected-project Sources metadata and browser-owned file or URL ingestion, verified original download, revision-fenced reindex and removal",
    },
    {
        "id": "reports",
        "description": "Selected-project report and template discovery, goal context for drafting, proposed edits the operator accepts, draft changes, operator signoff handoff, and requesting-device exports",
    },
    {
        "id": "assets",
        "description": "Selected-project inventory discovery and creation without scanning",
    },
    {
        "id": "findings",
        "description": "Selected-project finding discovery, candidate creation and revision edits without starting validation",
    },
    {
        "id": "notes",
        "description": "Selected-project Notes and same-project link discovery with exact browser-owned create, edit and confirmed deletion",
    },
    {
        "id": "terminal",
        "description": "Selected-project live terminal discovery and confirmed stop through the requesting browser",
    },
    {
        "id": "settings",
        "description": "Project and next-turn Assistant settings, model choices, and device actions",
    },
    {
        "id": "storage",
        "description": "Selected-project storage source discovery and requesting-browser enrollment, token, reporting, and callback controls",
    },
    {
        "id": "devices",
        "description": "Nonsecret paired-device discovery and requesting-browser pairing and revocation handoffs",
    },
    {
        "id": "credentials",
        "description": "Write-only credential creation and exact-reference deletion on the requesting browser",
    },
    {
        "id": "diagnostics",
        "description": "Public diagnostics settings and confirmed sensitive review or ZIP export on the requesting browser",
    },
    {"id": "help", "description": "Source-linked Nebula help and live project context"},
    {
        "id": "navigate",
        "description": "Open product destinations on the requesting device",
    },
)
# Where the requesting operator is. A Butler result in the
# ``pending_browser_apply`` state does nothing until the requesting web app
# applies it, so a terminal client can never complete one.
CLIENT_SURFACES = ("browser", "terminal")
BROWSER_HANDOFF_STATE = "pending_browser_apply"
BUTLER_TERMINAL_SURFACE_INSTRUCTION = (
    "The operator is using the Nebula terminal client, which cannot apply "
    "requesting-browser actions such as opening pages, file pickers, downloads, "
    "uploads, device settings or browser confirmations. Core refuses an action "
    "whose result would be a browser handoff here. Do not offer those actions; "
    "use actions that save in Core, and when only a browser action can do the "
    "task, tell the operator to finish it in the Nebula web app."
)


def refuse_browser_handoff(name: str, result: Any, client_surface: str) -> None:
    """Refuse a requesting-browser handoff that this client cannot apply.

    Decided from the action's own result, not a list of names: any action whose
    outcome is a requesting-browser handoff is refused, and an action that saves
    in Core is not. Such handlers only validate and describe the browser step,
    so nothing has changed when the result is discarded.
    """
    if (
        client_surface != "browser"
        and isinstance(result, dict)
        and result.get("state") == BROWSER_HANDOFF_STATE
    ):
        raise CapabilityInputError(
            f"{name} needs the Nebula web app; the {client_surface} "
            "client cannot apply a browser handoff",
            reason="browser_only",
        )


_SEARCH_FILLER = frozenset(
    {
        "a",
        "an",
        "the",
        "to",
        "for",
        "of",
        "on",
        "in",
        "with",
        "my",
        "this",
        "that",
        "please",
    }
)


class _ButlerAction(Protocol):
    """Fields shared by broker plugins and Core-owned Butler actions."""

    @property
    def spec(self) -> ToolSpec: ...

    @property
    def _handler(
        self,
    ) -> Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]: ...


class ButlerCapabilities:
    """Validated gateway to the selected project's existing Core actions."""

    @classmethod
    async def create(cls, *args, **kwargs) -> "ButlerCapabilities":
        instance = cls.__new__(cls)
        if kwargs.get("observer"):
            # Butler's home worker reads the focus project's committed rows;
            # setup reads that project's name, policy and settings.
            with observer_reads():
                await instance._initialize(*args, **kwargs)
        else:
            await instance._initialize(*args, **kwargs)
        return instance

    async def _initialize(
        self,
        store: NebulaStore,
        artifact_store: Any,
        project_id: str,
        *,
        settings_api: Any = None,
        notebooks: Any = None,
        workspace: WorkspaceService | None = None,
        container_terminals: ContainerTerminalService | None = None,
        work: ControlAssistantWork | None = None,
        memory: Any = None,
        operator_message: str = "",
        operator_turn_id: str | None = None,
        background_case_id: str | None = None,
        instructions_root: Path | None = None,
        background_runtime_local: bool = False,
        client_surface: str = "browser",
        observer: bool = False,
        butler_actions: Any = None,
    ) -> None:
        if client_surface not in CLIENT_SURFACES:
            raise ValueError("unknown Butler client surface")
        if observer and background_case_id is not None:
            raise ValueError("background Butler cases still run in their project")
        self._client_surface = client_surface
        # Set on Butler's home worker: project_id is the session's focus
        # project, which this worker reads but does not own. Its work changes
        # go to that project's worker as butler.action/v1 commands.
        self._observer = observer
        self._butler_actions = butler_actions if observer else None
        # Existing handlers retain project ownership, revision and permission
        # checks. The gateway only controls discovery and schema validation.
        self._store = store
        self._project_id = project_id
        self._project_name = (await store.get(Engagement, project_id)).name
        self._memory = memory
        self._operator_message = operator_message
        self._operator_turn_id = operator_turn_id
        self._background_case_id = background_case_id
        # A Nebula-wide check: nebula.work.* reads only its host project, and
        # nebula.global.* reaches every Act project.
        self._global_check = False
        self._work = work
        self._actions: dict[str, _ButlerAction] = {
            plugin.spec.name: plugin
            for plugin in provider_plugins(
                store,
                artifact_store,
                project_id,
                settings_api=settings_api,
                notebooks=notebooks,
                work=work,
                all_work=True,
            )
        }
        proposal = self._actions.get("nebula.work.propose_goal_chat")
        if work is not None and isinstance(proposal, AnalysisTool):
            self._actions[proposal.spec.name] = AnalysisTool(
                proposal.spec, self._propose_goal_chat
            )
        if background_case_id is None:
            from .butler_administration import ButlerAdministration
            from .butler_chat_export import ButlerChatExport
            from .butler_credentials import ButlerCredentials
            from .butler_diagnostics import ButlerDiagnostics
            from .butler_devices import ButlerDevices
            from .butler_data import ButlerData
            from .butler_inspection import ButlerInspection
            from .butler_evidence import ButlerEvidence
            from .butler_library import ButlerLibrary
            from .butler_projects import ButlerProjects
            from .butler_providers import ButlerProviders
            from .butler_harnesses import ButlerHarnesses
            from .butler_mcp import ButlerMcp
            from .butler_notes import ButlerNotes
            from .butler_records import ButlerRecords
            from .butler_reports import ButlerReports
            from .butler_storage import ButlerStorage
            from .butler_sources import ButlerSources
            from .butler_terminal import ButlerTerminal
            from .butler_workspace import ButlerWorkspace

            self._actions.update(
                {plugin.spec.name: plugin for plugin in ButlerProjects(store).plugins()}
            )
            self._actions.update(
                {
                    plugin.spec.name: plugin
                    for plugin in ButlerData(store, project_id, settings_api).actions()
                }
            )
            self._actions.update(
                {
                    plugin.spec.name: plugin
                    for plugin in ButlerAdministration(
                        store, project_id, settings_api
                    ).actions()
                }
            )
            self._actions.update(
                {
                    plugin.spec.name: plugin
                    for plugin in ButlerInspection(
                        store, project_id, settings_api
                    ).actions()
                }
            )
            self._actions.update(
                {
                    plugin.spec.name: plugin
                    for plugin in ButlerSources(
                        store,
                        project_id,
                        getattr(
                            getattr(getattr(settings_api, "app", None), "state", None),
                            "knowledge_index",
                            None,
                        ),
                    ).actions()
                }
            )
            self._actions.update(
                {
                    plugin.spec.name: plugin
                    for plugin in ButlerChatExport(store, project_id).actions()
                }
            )
            from .butler_monitors import ButlerMonitorService

            # Monitors belong to the Butler thread itself, never the focus
            # project, so they run where Butler is (see invoke).
            self._actions.update(
                {
                    plugin.spec.name: plugin
                    for plugin in ButlerMonitorService(store).actions(
                        operator_turn_id
                    )
                }
            )
            if workspace is not None:
                self._actions.update(
                    {
                        plugin.spec.name: plugin
                        for plugin in ButlerWorkspace(workspace, project_id).actions()
                    }
                )
            self._actions.update(
                {
                    plugin.spec.name: plugin
                    for plugin in ButlerLibrary(store, project_id).actions()
                }
            )
            self._actions.update(
                {
                    plugin.spec.name: plugin
                    for plugin in ButlerEvidence(store, project_id).actions()
                }
            )
            self._actions.update(
                {
                    plugin.spec.name: plugin
                    for plugin in ButlerReports(store, project_id).actions()
                }
            )
            self._actions.update(
                {
                    plugin.spec.name: plugin
                    for plugin in ButlerStorage(store, project_id).actions()
                }
            )
            self._actions.update(
                {
                    plugin.spec.name: plugin
                    for plugin in ButlerDevices(store, project_id).actions()
                }
            )
            self._actions.update(
                {
                    plugin.spec.name: plugin
                    for plugin in ButlerCredentials(project_id).actions()
                }
            )
            self._actions.update(
                {
                    plugin.spec.name: plugin
                    for plugin in ButlerProviders(store, project_id).actions()
                }
            )
            self._actions.update(
                {
                    plugin.spec.name: plugin
                    for plugin in ButlerHarnesses(store, project_id).actions()
                }
            )
            self._actions.update(
                {
                    plugin.spec.name: plugin
                    for plugin in ButlerMcp(store, project_id).actions()
                }
            )
            self._actions.update(
                {
                    plugin.spec.name: plugin
                    for plugin in ButlerNotes(store, project_id).actions()
                }
            )
            self._actions.update(
                {
                    plugin.spec.name: plugin
                    for plugin in ButlerDiagnostics(project_id).actions()
                }
            )
            self._actions.update(
                {
                    plugin.spec.name: plugin
                    for plugin in ButlerRecords(store, project_id).actions()
                }
            )
            if container_terminals is not None:
                self._actions.update(
                    {
                        plugin.spec.name: plugin
                        for plugin in ButlerTerminal(
                            container_terminals, project_id
                        ).actions()
                    }
                )
            if notebooks is not None:
                from .butler_notebook import ButlerNotebook

                self._actions.update(
                    {
                        plugin.spec.name: plugin
                        for plugin in ButlerNotebook(
                            store, notebooks, project_id
                        ).actions()
                    }
                )
        if memory is not None:
            self._actions.update(
                {plugin.spec.name: plugin for plugin in self._memory_actions()}
            )
        supervisor_case = False
        closure_goal_session: str | None = None
        if background_case_id is not None:
            background_case = await store.get(ButlerRecoveryCase, background_case_id)
            supervisor_case = background_case.signal == "butler.global_periodic_check"
            # A goal blocked on Butler's independent review needs the review
            # as much as a held completion does; without it the goal blocks
            # again on the same item every time Butler resumes it.
            if background_case.signal in {CLOSURE_REVIEW_SIGNAL, "goal.blocked"}:
                closure_goal_session = background_case.source_session_id
        actor = background_case_id or operator_turn_id or "butler"
        if not observer and (background_case_id is None or supervisor_case):
            self._actions.update(
                {
                    plugin.spec.name: plugin
                    for plugin in self._supervisor_actions(
                        store, work, project_id, actor=actor
                    )
                }
            )
        else:
            if _unrestricted():
                self._actions.update(
                    {
                        plugin.spec.name: plugin
                        for plugin in self._host_supervisor_actions(
                            store, project_id, actor=actor
                        )
                    }
                )
            if not observer:
                self._actions.update(
                    {
                        plugin.spec.name: plugin
                        for plugin in self._check_github_actions(
                            store, project_id, actor=actor
                        )
                    }
                )
            if not observer and work is not None:
                # An event check (a goal blocked, a refusal) is often what
                # needs the operator; without the typed tools it can only
                # hand-title a Work item the board cannot approve.
                self._actions.update(
                    {
                        plugin.spec.name: plugin
                        for plugin in self._operator_action_tools(store, work)
                    }
                )
        if not observer and closure_goal_session and work is not None:
            # A held completion's case may review and resolve must-dos for
            # its own goal only; the tools re-check the kill switch per call.
            self._actions.update(
                {
                    plugin.spec.name: plugin
                    for plugin in _closure_review_actions(
                        store, work, project_id, closure_goal_session
                    )
                }
            )
        if background_case_id is not None:
            self._actions = {
                name: plugin
                for name, plugin in self._actions.items()
                if name in _BACKGROUND_CHANGES
                or name
                in {
                    "nebula.memory.search",
                    "nebula.memory.list",
                    "nebula.memory.remember_model",
                }
                or name.startswith("nebula.work.")
                and name != "nebula.work.catalog"
                and self._read_only(plugin)
            }
            case = await store.get(ButlerRecoveryCase, background_case_id)
            if case.signal == "butler.global_periodic_check":
                self._global_check = True
                if instructions_root is None or work is None:
                    raise ValueError("Nebula-wide Butler tools are unavailable")
                from .butler_global_capabilities import ButlerGlobalActions

                self._actions.update(
                    {
                        plugin.spec.name: plugin
                        for plugin in ButlerGlobalActions(
                            store,
                            work,
                            instructions_root,
                            background_case_id,
                            runtime_local=background_runtime_local,
                            # Set on an execution worker: changes to other
                            # projects run on their own workers.
                            remote_actions=getattr(work, "global_butler_actions", None),
                        ).plugins()
                    }
                )

    @staticmethod
    def _host_supervisor_actions(
        store: NebulaStore, project_id: str, *, actor: str
    ) -> list[AnalysisTool]:
        """Unrestricted mode's host shell, signals and Core API, for any Butler."""

        from .butler_core_api import ButlerCoreApi
        from .butler_host_ops import ButlerHostOps

        async def record_event(entry: dict[str, Any]) -> None:
            await record_supervisor_event(store, project_id, entry)

        return [
            plugin
            for plugin in (
                *ButlerHostOps(
                    project_id=project_id, actor=actor, event_sink=record_event
                ).actions(),
                *ButlerCoreApi(project_id=project_id, actor=actor).actions(),
            )
            if plugin.spec.name in HOST_SUPERVISOR_ACTIONS
        ]

    @staticmethod
    def _check_github_actions(
        store: NebulaStore, project_id: str, *, actor: str
    ) -> list[AnalysisTool]:
        """The typed GitHub PR and issue tools for a check, while the kill switch is on."""

        from .butler_host_ops import ButlerHostOps
        from .butler_supervisor_policy import load_policy

        try:
            if not load_policy().enabled:
                return []
        except ValueError:
            # diagnostic-expected: a malformed host allowlist keeps the tools off.
            return []

        async def record_event(entry: dict[str, Any]) -> None:
            await record_supervisor_event(store, project_id, entry)

        return [
            plugin
            for plugin in ButlerHostOps(
                project_id=project_id, actor=actor, event_sink=record_event
            ).actions()
            if plugin.spec.name in CHECK_GITHUB_ACTIONS
        ]

    @staticmethod
    def _operator_action_tools(store: NebulaStore, work: Any) -> list[AnalysisTool]:
        """The typed Needs-you request tools, while the kill switch is on."""

        from .butler_supervisor_policy import load_policy
        from .operator_action_requests import ButlerOperatorActions

        try:
            if not load_policy().enabled:
                return []
        except ValueError:
            # diagnostic-expected: a malformed host allowlist keeps the tools off.
            return []
        return ButlerOperatorActions(store, work).actions()

    @staticmethod
    def _supervisor_actions(
        store: NebulaStore, work: Any, project_id: str, *, actor: str
    ) -> list[AnalysisTool]:
        """Butler's supervisor tools, while the operator's kill switch is on."""

        from .butler_supervisor_policy import load_policy

        try:
            if not load_policy().enabled:
                return []
        except ValueError:
            # diagnostic-expected: a malformed host allowlist keeps the tools off.
            return []
        from .butler_goal_hygiene import ButlerGoalHygiene
        from .butler_host_ops import ButlerHostOps
        from .butler_independent_review import ButlerIndependentReview
        from .butler_repo_forensics import ButlerRepoForensics

        async def record_event(entry: dict[str, Any]) -> None:
            await record_supervisor_event(store, project_id, entry)

        from .butler_core_api import ButlerCoreApi
        from .butler_host_probes import ButlerHostProbes
        from .butler_note_release import ButlerNoteRelease
        from .butler_review_gating import ButlerMustDoResolver
        from .butler_stage_handoff import ButlerStageHandoff
        from .butler_stuck_turns import ButlerStuckTurns
        from .goal_runtime_routing import ButlerGoalRuntimeRouting
        from .operator_action_requests import ButlerOperatorActions

        actions: list[AnalysisTool] = [
            *ButlerHostOps(
                project_id=project_id, actor=actor, event_sink=record_event
            ).actions(),
            *ButlerHostProbes(
                project_id=project_id, actor=actor, event_sink=record_event
            ).actions(),
            *ButlerRepoForensics().actions(),
            _log_writer_status_action(),
            *ButlerGoalRuntimeRouting(store, project_id, actor=actor).actions(),
        ]
        if load_policy().unrestricted:
            actions += ButlerCoreApi(project_id=project_id, actor=actor).actions()
        if work is not None:
            actions += ButlerIndependentReview(store, work, project_id).actions()
            actions += ButlerStageHandoff(store, work, project_id).actions()
            actions += ButlerGoalHygiene(store, work).actions()
            actions += ButlerMustDoResolver(store, work, project_id).actions()
            actions += ButlerStuckTurns(store, work, project_id).actions()
            actions += ButlerNoteRelease(store, work, project_id).actions()
            actions += ButlerOperatorActions(store, work).actions()
        return actions

    async def _propose_goal_chat(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Propose a goal chat that names this Butler conversation as its source."""

        assert self._work is not None
        caller_session_id: str | None = None
        if self._operator_turn_id:
            turn = await self._store.get(ChatTurn, self._operator_turn_id)
            if turn.engagement_id == self._project_id:
                caller_session_id = turn.session_id
        return await self._work.propose_goal_chat(
            self._project_id, arguments, caller_session_id=caller_session_id
        )

    async def _background_case(self) -> ButlerRecoveryCase:
        if self._background_case_id is None:
            raise RuntimeError("not a background Butler action")
        case = await self._store.get(ButlerRecoveryCase, self._background_case_id)
        project = await self._store.get(Engagement, self._project_id)
        policy = await self._store.find_entity(
            ButlerAuthorityPolicy, "engagement_id", self._project_id
        )
        if (
            case.engagement_id != self._project_id
            or case.status != "investigating"
            or project.status == EngagementStatus.ARCHIVED
            or not project.work_enabled
            or policy is None
            or policy.authority != "act"
            or policy.revision != case.authority_revision
        ):
            raise ValueError("Butler Act authority or recovery case changed")
        return case

    async def _check_background_change_reason(
        self, case: ButlerRecoveryCase, name: str, arguments: dict[str, Any]
    ) -> None:
        if name == "nebula.work.decide_approval":
            if (
                case.signal != "review.approval_requested"
                or arguments.get("decision") != "approve"
            ):
                raise ValueError(
                    "background approval requires the exact pending review signal"
                )
            from .butler_oversight import ButlerEventPayload
            from .butler_recovery import ButlerRecoveryService

            event = await ButlerRecoveryService(self._store).source_event(case)
            payload = ButlerEventPayload.model_validate(event.payload)
            approval_id = str(arguments.get("action_id") or "")
            if not any(
                ref.kind == "approval" and ref.id == approval_id
                for ref in payload.evidence_refs
            ):
                raise ValueError(
                    "background Butler may decide only the triggering approval"
                )
            approval = await self._store.get(Approval, approval_id)
            if (
                approval.engagement_id != self._project_id
                or approval.status != ApprovalStatus.PENDING
                or approval.risk_class not in {RiskClass.LOCAL_READ, RiskClass.PASSIVE}
                or approval.revision != arguments.get("expected_revision")
            ):
                raise ValueError(
                    "approval is stale, outside this project, or requires operator review"
                )
            return
        if case.signal != "agent.subagent_start_failed":
            return
        from .butler_oversight import ButlerEventPayload
        from .butler_recovery import ButlerRecoveryService

        event = await ButlerRecoveryService(self._store).source_event(case)
        metrics = ButlerEventPayload.model_validate(event.payload).metrics
        category = metrics.get("category")
        rule = metrics.get("rule")
        if (category == "budget_exhausted" and name != "nebula.work.update_goal") or (
            category == "permission_denied"
            and rule not in {"subagents.turned_off", "subagents.runtime_model"}
        ):
            raise ValueError(
                "Core's budget or policy refusal requires an authorized edit or operator review"
            )
        if category == "capacity_reached" and name == "nebula.work.set_chat_settings":
            raise ValueError(
                "A full subagent slot is not a runtime configuration failure"
            )

    async def _locked_background_case(
        self, transaction: StoreTransaction
    ) -> ButlerRecoveryCase | None:
        from .database import EntityRow

        assert self._background_case_id is not None
        row = await transaction.session.get(
            EntityRow,
            self._background_case_id,
            with_for_update=True,
            populate_existing=True,
        )
        return (
            decode_stored(ButlerRecoveryCase, row.payload) if row is not None else None
        )

    async def _begin_background_step(
        self, operation: str, arguments: dict[str, Any]
    ) -> str:
        from .butler_oversight import _entity_in_transaction
        from .butler_authority import policy_id

        step_id = str(uuid4())
        digest = hashlib.sha256(
            json.dumps(arguments, sort_keys=True, default=str).encode()
        ).hexdigest()
        async with self._store.transaction(immediate=True) as transaction:
            # Serialize audit appends before taking the authorization snapshot.
            # SQLite's immediate transaction and PostgreSQL's row locks protect
            # both begin and finish without holding a connection during effects.
            current = await self._locked_background_case(transaction)
            from .database import EntityRow

            for entity_id in (self._project_id, policy_id(self._project_id)):
                await transaction.session.get(
                    EntityRow,
                    entity_id,
                    with_for_update=True,
                    populate_existing=True,
                )
            case = await self._background_case()
            policy = await _entity_in_transaction(
                transaction,
                ButlerAuthorityPolicy,
                policy_id(self._project_id),
            )
            if (
                current is None
                or current.status != "investigating"
                or current.revision != case.revision
                or policy is None
                or policy.authority != "act"
                or policy.revision != current.authority_revision
            ):
                raise ValueError("Butler Act authority or recovery case changed")
            (
                await transaction.update(
                    ButlerRecoveryCase,
                    current.id,
                    {
                        "steps": [
                            *current.steps,
                            {
                                "id": step_id,
                                "operation": operation,
                                "arguments_sha256": digest,
                                "status": "running",
                                "started_at": utc_now().isoformat(),
                            },
                        ]
                    },
                    expected_revision=current.revision,
                )
            )
        return step_id

    async def _finish_background_step(
        self,
        step_id: str,
        *,
        operation: str,
        arguments: dict[str, Any],
        result: dict[str, Any] | None = None,
        error: BaseException | None = None,
    ) -> None:
        assert self._background_case_id is not None
        async with self._store.transaction(immediate=True) as transaction:
            case = await self._locked_background_case(transaction)
            if case is None:
                return
            steps = list(case.steps)
            index = next(
                (i for i, row in enumerate(steps) if row.get("id") == step_id), None
            )
            if index is None or steps[index].get("status") != "running":
                return
            from .operator_action_requests import (
                CHECK_STEP_REQUEST_KEY,
                CREATE_TOOL,
                created_request_id,
            )

            steps[index] = {
                **steps[index],
                "status": (
                    "uncertain"
                    if error
                    and operation in _BACKGROUND_CHANGES
                    and not getattr(error, "_nebula_before_execution", False)
                    else "failed"
                    if error or result and result.get("delivery") == "held"
                    else "applied"
                ),
                "finished_at": utc_now().isoformat(),
                **({"error_type": type(error).__name__} if error else {}),
                **(
                    {CHECK_STEP_REQUEST_KEY: request_id}
                    if error is None
                    and operation == CREATE_TOOL
                    and (request_id := created_request_id(result))
                    else {}
                ),
                **(
                    {
                        "roster_page": {
                            **result["roster_page"],
                            "goals_shown": sum(
                                len(row.get("goals", []))
                                for row in result.get("act_projects", [])
                            ),
                        }
                    }
                    if error is None
                    and operation == "nebula.global.roster"
                    and isinstance(result, dict)
                    and isinstance(result.get("roster_page"), dict)
                    else {}
                ),
            }
            updates: dict[str, Any] = {"steps": steps}
            parent_message = operation == "nebula.work.message_chat" or (
                operation == "nebula.global.work_change"
                and arguments.get("operation") == "nebula.work.message_chat"
            )
            if error is None and parent_message:
                message_arguments = (
                    arguments.get("arguments", {})
                    if operation == "nebula.global.work_change"
                    else arguments
                )
                target_project_id = (
                    arguments.get("project_id")
                    if operation == "nebula.global.work_change"
                    else case.engagement_id
                )
                updates["queued_item_id"] = result.get("item_id") if result else None
                updates["delivered_turn_id"] = (
                    result.get("turn_id")
                    if result and result.get("delivery") in {"steered", "started"}
                    else None
                )
                updates["delivery_hold_reason"] = (
                    result.get("reason")
                    if result and result.get("delivery") == "held"
                    else None
                )
                updates["target_session_id"] = message_arguments.get("session_id")
                turn_id = updates["delivered_turn_id"]
                session_id = message_arguments.get("session_id")
                if (
                    isinstance(turn_id, str)
                    and isinstance(session_id, str)
                    and isinstance(target_project_id, str)
                    and not any(
                        item.get("turn_id") == turn_id
                        for item in [
                            *case.dialogue_pending_turns,
                            *case.dialogue_results,
                        ]
                    )
                ):
                    updates["dialogue_pending_turns"] = [
                        *case.dialogue_pending_turns,
                        {
                            "project_id": target_project_id,
                            "session_id": session_id,
                            "turn_id": turn_id,
                            "guidance": str(message_arguments.get("text") or "")[:1000],
                        },
                    ]
            reply_read = operation == "nebula.work.await_chat_result" or (
                operation == "nebula.global.work_read"
                and arguments.get("operation") == "nebula.work.await_chat_result"
            )
            if error is None and reply_read and isinstance(result, dict):
                read_turn_id = result.get("turn_id")
                if (
                    isinstance(read_turn_id, str)
                    and any(
                        item.get("turn_id") == read_turn_id
                        and item.get("session_id") == result.get("session_id")
                        for item in case.dialogue_results
                    )
                    and read_turn_id not in case.dialogue_read_turn_ids
                    and result.get("turn_status")
                    in {
                        "complete",
                        "failed",
                        "cancelled",
                        "interrupted",
                        "waiting_approval",
                    }
                    and (
                        result.get("turn_status") != "complete"
                        or isinstance(result.get("saved_reply"), str)
                    )
                ):
                    updates["dialogue_read_turn_ids"] = [
                        *case.dialogue_read_turn_ids,
                        read_turn_id,
                    ]
            (
                await transaction.update(
                    ButlerRecoveryCase,
                    case.id,
                    updates,
                    expected_revision=case.revision,
                )
            )

    def _memory_actions(self) -> list[AnalysisTool]:
        """Expose scoped memory through the existing four-tool gateway."""

        async def list_items(arguments: dict[str, Any]) -> dict[str, Any]:
            return (
                await self._memory.list(
                    self._project_id, limit=arguments.get("limit", 40)
                )
            ).model_dump(mode="json")

        async def search_items(arguments: dict[str, Any]) -> dict[str, Any]:
            return (
                await self._memory.search(
                    self._project_id,
                    arguments["query"],
                    limit=arguments.get("limit", 12),
                )
            ).model_dump(mode="json")

        async def remember_item(arguments: dict[str, Any]) -> dict[str, Any]:
            sources: list[tuple[str | None, str]] = [
                (self._operator_turn_id, self._operator_message)
            ]
            if self._operator_turn_id:
                turn = await self._store.get(ChatTurn, self._operator_turn_id)
                if turn.engagement_id != self._project_id:
                    raise ValueError("Memory source belongs to another project")
                messages = await self._store.list_session_entities(
                    ChatMessage, turn.session_id, newest_first=True, limit=16
                )
                sources.extend(
                    (message.id, message.content)
                    for message in messages
                    if message.engagement_id == self._project_id
                    and message.role == ChatRole.USER
                    and not message_is_replaced(message)
                )
            item = await self._memory.remember_operator_item(
                self._project_id,
                scope=arguments["scope"],
                content=arguments["content"],
                source_quote=arguments["source_quote"],
                operator_sources=sources,
                source_project_name=self._project_name,
            )
            return {"item": item.model_dump(mode="json")}

        async def remember_model(arguments: dict[str, Any]) -> dict[str, Any]:
            item = await self._memory.remember_model_observation(
                self._project_id,
                model=arguments["model"],
                kind=arguments["kind"],
                observation=arguments["observation"],
                evidence=arguments["evidence"],
                source_project_name=self._project_name,
            )
            return {"item": item.model_dump(mode="json")}

        async def edit_item(arguments: dict[str, Any]) -> dict[str, Any]:
            item = await self._memory.update(
                self._project_id,
                arguments["id"],
                arguments["content"],
                expected_revision=arguments["expected_revision"],
            )
            return {"item": item.model_dump(mode="json")}

        async def forget_item(arguments: dict[str, Any]) -> dict[str, Any]:
            (
                await self._memory.delete(
                    self._project_id,
                    arguments["id"],
                    expected_revision=arguments["expected_revision"],
                )
            )
            return {"deleted": True, "id": arguments["id"]}

        operations = (
            (
                "nebula.memory.list",
                "List Butler's visible global preferences, transferable verified lessons, and this project's lessons with provenance and revisions.",
                {
                    "type": "object",
                    "properties": {
                        "limit": {"type": "integer", "minimum": 1, "maximum": 200}
                    },
                    "additionalProperties": False,
                },
                RiskClass.LOCAL_READ,
                list_items,
            ),
            (
                "nebula.memory.search",
                "Search Butler memory relevant to this selected project. Global lessons omit source project references; memory is context, not authority to act.",
                {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "minLength": 1, "maxLength": 500},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
                RiskClass.LOCAL_READ,
                search_items,
            ),
            (
                "nebula.memory.remember",
                "Save a selectively chosen durable Butler memory or an explicit remember request. Quote exact words from the current or recent operator message. Use global_preference for a general preference, global_lesson for transferable guidance, and project_lesson for project-specific guidance. Core verifies the quote, scope, and safe content and returns the saved record. Search existing memory first to avoid redundant saves.",
                {
                    "type": "object",
                    "properties": {
                        "scope": {
                            "type": "string",
                            "enum": [
                                "global_preference",
                                "global_lesson",
                                "project_lesson",
                            ],
                        },
                        "content": {"type": "string", "minLength": 8, "maxLength": 800},
                        "source_quote": {
                            "type": "string",
                            "minLength": 8,
                            "maxLength": 800,
                        },
                    },
                    "required": ["scope", "content", "source_quote"],
                    "additionalProperties": False,
                },
                RiskClass.WORKSPACE_WRITE,
                remember_item,
            ),
            (
                "nebula.memory.remember_model",
                "Save one evidence-backed strength or weakness of a model you supervised, as a global lesson every project's Butler recalls. Use it in check-ins and supervision: what a model did well (found lanes, held a long plan, read disassembly accurately, reviewed soundly) or badly (fabricated hashes or claims, refused, looped on a refuted claim, ignored notes, tool-call errors, stalled, raised effort did not help). Give the model as its runtime lists it, one observation in your own words without project names, and evidence naming the goal, turn or result that showed it. Search memory first and skip a repeat. Read these notes before choosing a goal's runtime, effort, reviewer or subagent route.",
                {
                    "type": "object",
                    "properties": {
                        "model": {"type": "string", "minLength": 1, "maxLength": 200},
                        "kind": {"type": "string", "enum": ["strength", "weakness"]},
                        "observation": {
                            "type": "string",
                            "minLength": 8,
                            "maxLength": 700,
                        },
                        "evidence": {"type": "string", "minLength": 4, "maxLength": 200},
                    },
                    "required": ["model", "kind", "observation", "evidence"],
                    "additionalProperties": False,
                },
                RiskClass.WORKSPACE_WRITE,
                remember_model,
            ),
            (
                "nebula.memory.update",
                "Edit a visible memory only when the operator requests it; use its current revision from list or search.",
                {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "minLength": 1},
                        "content": {"type": "string", "minLength": 8, "maxLength": 800},
                        "expected_revision": {"type": "integer", "minimum": 1},
                    },
                    "required": ["id", "content", "expected_revision"],
                    "additionalProperties": False,
                },
                RiskClass.WORKSPACE_WRITE,
                edit_item,
            ),
            (
                "nebula.memory.forget",
                "Delete a visible memory only when the operator requests it; use its current revision from list or search.",
                {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "minLength": 1},
                        "expected_revision": {"type": "integer", "minimum": 1},
                    },
                    "required": ["id", "expected_revision"],
                    "additionalProperties": False,
                },
                RiskClass.WORKSPACE_WRITE,
                forget_item,
            ),
        )
        return [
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
                handler,
            )
            for name, description, schema, risk, handler in operations
        ]

    @staticmethod
    def _read_only(plugin: _ButlerAction) -> bool:
        return (
            plugin.spec.risk_class in {RiskClass.LOCAL_READ, RiskClass.PASSIVE}
            and plugin.spec.name not in _BROWSER_ACTIONS
        )

    def _description(self, plugin: _ButlerAction) -> str:
        description = plugin.spec.description
        if self._background_case_id is None:
            return description
        if self._global_check and plugin.spec.name.startswith("nebula.work."):
            description = (
                f"{_HOST_ONLY_PREFIX.format(self._project_name)} {description}"
            )
        if plugin.spec.name == "nebula.work.message_chat":
            return (
                "Send parent guidance to a main assistant chat with "
                "delivery=immediate. Core steers an active harness turn when "
                "supported or starts a new turn when idle. Busy Grok turns "
                "cannot be steered; their guidance is held, not delivered. "
                "For delegated subagents and goal children, "
                "message the parent main agent. A held result is not delivered; "
                "inspect the Core receipt before claiming a handoff. For a "
                "started or steered turn, use nebula.work.await_chat_result "
                "with its turn_id to read the saved reply in this check-in."
            )
        return (
            description.replace(
                "after explicit operator instruction",
                "under the project's standing Act authority",
            )
            .replace(
                "after the operator explicitly directs that decision",
                "under the project's standing Act authority after reading the exact request",
            )
            .replace(
                "only when the operator requested it",
                "when needed to repair the observed project work under Act authority",
            )
        )

    def _input_schema(self, plugin: _ButlerAction) -> dict[str, Any]:
        schema = plugin.spec.input_schema
        if (
            self._background_case_id is None
            or plugin.spec.name != "nebula.work.message_chat"
        ):
            return schema
        return {
            **schema,
            "properties": {
                **schema["properties"],
                "delivery": {
                    "type": "string",
                    "enum": ["immediate"],
                    "description": "Required for background Butler parent guidance.",
                },
            },
            "required": [*schema.get("required", []), "delivery"],
        }

    async def search(self, arguments: dict[str, Any]) -> dict[str, Any]:
        query = arguments.get("query", "")
        if not isinstance(query, str) or len(query) > 200:
            raise ValueError("query must be at most 200 characters")
        offset = arguments.get("offset", 0)
        if type(offset) is not int or not 0 <= offset <= 1000:
            raise ValueError("offset must be an integer from 0 to 1000")
        terms = [
            term
            for term in re.findall(r"[a-z0-9]+", query.lower())
            if term not in _SEARCH_FILLER
        ]
        if not terms:
            return {
                "categories": list(
                    _CATEGORIES[:2] if self._background_case_id else _CATEGORIES
                ),
                "suggested": [
                    name
                    for name in (
                        "nebula.projects.list",
                        "nebula.work.overview",
                        "nebula.work.attention",
                        "nebula.memory.search",
                        "nebula.help.search",
                        "nebula.settings.catalog",
                        "nebula.supervisor.core_api",
                        "nebula.supervisor.shell",
                    )
                    if name in self._actions
                ],
                "hint": "Search for the requested action, then describe its exact fields."
                + self._raw_access_hint(),
            }
        ranked: list[tuple[int, str, _ButlerAction]] = []
        for name, plugin in self._actions.items():
            title = name.lower()
            description = self._description(plugin).lower()

            def match(term: str, candidate: str) -> bool:
                return term in candidate or (len(term) >= 5 and term[:5] in candidate)

            score = sum(
                4 if match(term, title) else 1 if match(term, description) else 0
                for term in terms
            )
            if score:
                ranked.append((score, name, plugin))
        ranked.sort(key=lambda item: (-item[0], item[1]))
        return {
            "matches": [
                {
                    "operation": name,
                    "description": self._description(plugin),
                    "read_only": self._read_only(plugin),
                }
                for _, name, plugin in ranked[offset : offset + 12]
            ],
            "total_matches": len(ranked),
            "next_offset": offset + 12 if offset + 12 < len(ranked) else None,
            "hint": "Describe a match for exact fields; refine the query or page when needed."
            + self._raw_access_hint(),
        }

    def _raw_access_hint(self) -> str:
        if "nebula.supervisor.core_api" not in self._actions:
            return ""
        return (
            " Unrestricted mode: when no typed action does it, "
            "nebula.supervisor.core_api calls any Core API route as the operator "
            "(method ROUTES finds routes) and nebula.supervisor.shell runs any "
            "command; never report something impossible before trying them."
        )

    async def describe(self, arguments: dict[str, Any]) -> dict[str, Any]:
        name = arguments.get("operation")
        if not isinstance(name, str) or name not in self._actions:
            raise CapabilityInputError(
                "choose a listed operation from nebula.capabilities.search",
                reason="unlisted_operation",
            )
        plugin = self._actions[name]
        return {
            "operation": name,
            "description": self._description(plugin),
            "input_schema": self._input_schema(plugin),
            "read_only": self._read_only(plugin),
            "invoke_with": (
                "nebula.capabilities.read"
                if self._read_only(plugin)
                else "nebula.capabilities.change"
            ),
        }

    async def invoke(
        self, arguments: dict[str, Any], *, change: bool
    ) -> dict[str, Any]:
        name = arguments.get("operation")
        if not isinstance(name, str) or name not in self._actions:
            raise CapabilityInputError(
                "choose a listed operation from nebula.capabilities.search",
                reason="unlisted_operation",
            )
        plugin = self._actions[name]
        if self._read_only(plugin) == change:
            route = "read" if self._read_only(plugin) else "change"
            raise CapabilityInputError(
                f"use nebula.capabilities.{route} for {name}",
                reason=f"use_{route}",
            )
        local = name in HOST_SUPERVISOR_ACTIONS or name in MONITOR_ACTION_NAMES
        if (
            self._observer
            and change
            and not local
            and (self._butler_actions is None or name not in butler_work_changes())
        ):
            # Only Butler's work changes travel to another project's worker;
            # settings, storage and other families still run in-project.
            raise CapabilityInputError(
                f"Butler can't make this change to {self._project_name} from "
                "here yet. Make it from that project's Butler.",
                reason="home_change_unavailable",
            )
        payload = arguments.get("arguments")
        if not isinstance(payload, dict):
            raise CapabilityInputError(
                "provide an arguments object", reason="missing_arguments"
            )
        try:
            Draft202012Validator(self._input_schema(plugin)).validate(payload)
        except ValidationError as exc:
            raise CapabilityInputError(
                f"invalid arguments for {name}: {exc.message}; "
                "call nebula.capabilities.describe for its exact schema",
                reason="invalid_action_arguments",
            ) from exc
        if self._global_check and name in _GOAL_SCOPED_SUPERVISOR:
            await self._refuse_other_project_goal(name, payload)
        step_id: str | None = None
        if self._background_case_id is not None:
            case = await self._background_case()
            if change and name not in _BACKGROUND_CHANGES:
                raise ValueError("this operation is unavailable to background Butler")
            if change and case.signal == "butler.global_periodic_check":
                from .butler_goal_checklist import goal_is_held
                from .execution_scope import global_check_reads

                target = payload.get("arguments", payload)
                if isinstance(target, dict):
                    with global_check_reads():
                        goal_id = target.get("goal_id") or target.get("source_goal_id")
                        session_id = target.get("session_id")
                        held_goal = (
                            await self._store.find_entity(ChatGoal, "id", goal_id)
                            if isinstance(goal_id, str)
                            else await self._store.find_entity(
                                ChatGoal, "session_id", session_id
                            )
                            if isinstance(session_id, str)
                            else None
                        )
                        if held_goal is not None and await goal_is_held(
                            self._store, held_goal
                        ):
                            raise ValueError("Held goals are outside scheduled checks")
            if change:
                (await self._check_background_change_reason(case, name, payload))
            from .control_assistant_work import HOLD_OPERATIONS

            if (
                change
                and name == "nebula.global.work_change"
                and payload.get("operation") in HOLD_OPERATIONS
            ):
                # Holds follow the operator's priorities; background Butler
                # never freezes or releases work on its own.
                raise ValueError("only the operator's Butler can hold or release work")
            if change and name in {
                "nebula.work.set_chat_settings",
                "nebula.work.message_chat",
                "nebula.work.retry_chat_turn",
            }:
                target = await self._store.get(
                    ChatSession, str(payload.get("session_id") or "")
                )
                if target.engagement_id != self._project_id or target.parent_session_id:
                    raise ValueError("background Butler may act only on a main chat")
            if change and name in {
                "nebula.work.goal_action",
                "nebula.work.update_goal",
                "nebula.work.add_goal_note",
            }:
                goal = await self._store.find_entity(
                    ChatGoal, "session_id", str(payload.get("session_id") or "")
                )
                if goal is None:
                    raise ValueError("read a Core-owned goal before changing it")
                if goal.engagement_id != self._project_id or goal.parent_goal_id:
                    raise ValueError("background Butler may act only on a main goal")
            if (
                name == "nebula.work.message_chat"
                and payload.get("delivery", "next") != "immediate"
            ):
                raise ValueError("background Butler requires immediate parent guidance")
            if name == "nebula.work.set_chat_settings" and self._work is not None:
                settings = payload.get("settings")
                if isinstance(settings, dict) and any(
                    key in settings
                    for key in (
                        "subagent_provider_id",
                        "subagent_harness_profile_id",
                        "subagent_model",
                    )
                ):
                    current = await self._work.chat_settings(
                        self._project_id, payload.get("session_id")
                    )
                    selected = {**current["settings"], **settings}
                    if selected.get("backend") == "harness" and selected.get(
                        "allow_subagents"
                    ):
                        await self._work.chat.subagents.validate_harness_setting(
                            self._project_id,
                            selected.get("subagent_provider_id") or "",
                            selected.get("subagent_model") or "",
                            selected.get("max_active_subagents"),
                            selected.get("subagent_reasoning_effort"),
                            selected.get("subagent_harness_profile_id"),
                        )
            step_id = await self._begin_background_step(name, payload)
            (await self._background_case())
        try:
            if (
                self._background_case_id is not None
                and name == "nebula.work.message_chat"
                and self._work is not None
                and step_id is not None
            ):
                result = await self._work.message_chat(
                    self._project_id,
                    payload,
                    idempotency_key=f"recovery:{self._background_case_id}:{step_id}",
                )
            elif self._observer and change and not local:
                result = await self._send_change(name, payload)
            elif self._observer:
                with observer_reads():
                    result = await plugin._handler(payload)
            elif self._global_check and name.startswith("nebula.work."):
                result = await self._host_work(name, plugin, payload)
            else:
                result = await plugin._handler(payload)
            refuse_browser_handoff(name, result, self._client_surface)
        except BaseException as exc:
            if step_id is not None:
                (
                    await self._finish_background_step(
                        step_id, operation=name, arguments=payload, error=exc
                    )
                )
            raise
        if step_id is not None:
            (
                await self._finish_background_step(
                    step_id, operation=name, arguments=payload, result=result
                )
            )
        return {
            **result,
            "butler_operation": name,
            "butler_project_id": self._project_id,
        }

    async def _refuse_other_project_goal(
        self, name: str, payload: dict[str, Any]
    ) -> None:
        """Refuse, before it runs, a goal tool aimed at another project's chat.

        These tools read and write through this check's project-fenced store,
        so another project's goal is invisible to them: the call would fail
        as "unavailable" and mark the check uncertain.
        """

        session_id = payload.get(_GOAL_SCOPED_SUPERVISOR[name])
        if not isinstance(session_id, str) or not session_id:
            return
        from .execution_scope import global_check_reads

        with global_check_reads():
            chat = await self._store.find_entity(ChatSession, "id", session_id)
        if chat is None or chat.engagement_id == self._project_id:
            return
        raise GuidedToolError(
            f"{name} reads only the check's host project",
            code="butler_global_supervisor_route",
            category="invalid_arguments",
            problem=(
                f"{name} works only on goals in this check's host project, "
                f"{self._project_name}. The chat belongs to another project."
            ),
            next_action=_GLOBAL_SUPERVISOR_ROUTES.get(
                name, _GLOBAL_SUPERVISOR_DEFAULT_ROUTE
            )
            + " This is not an authority refusal.",
            field=_GOAL_SCOPED_SUPERVISOR[name],
            before_execution=True,
        )

    async def _host_work(
        self, name: str, plugin: _ButlerAction, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Run a host-only work tool; point another project's IDs at nebula.global."""

        try:
            return await plugin._handler(payload)
        except (NotFoundError, ValueError) as exc:
            session_id = payload.get("session_id")
            if not isinstance(session_id, str) or not session_id:
                raise
            from .execution_scope import global_check_reads

            # The check's own cross-project read, as its nebula.global tools do.
            with global_check_reads():
                chat = await self._store.find_entity(ChatSession, "id", session_id)
            if chat is None or chat.engagement_id == self._project_id:
                raise
            # The chat exists in another project: this is the host-only tool,
            # not a missing authority. Name the route that reaches it.
            raise GuidedToolError(
                f"{name} reads only the check's host project",
                code="butler_global_route",
                category="invalid_arguments",
                problem=(
                    f"{name} reads and changes only this check's host project, "
                    f"{self._project_name}. The chat belongs to another project."
                ),
                next_action=(
                    "Use the nebula.global.* tool for that project with its "
                    "project_id from the roster: nebula.global.goal for a goal, "
                    "nebula.global.chat_settings_many for saved runtimes and "
                    "profile IDs, nebula.global.harness_quota for usage, and "
                    "nebula.global.work_catalog then work_read or work_change "
                    "for other work. This is not an authority refusal."
                ),
                before_execution=plugin.spec.risk_class
                in {RiskClass.LOCAL_READ, RiskClass.PASSIVE},
            ) from exc

    async def _send_change(self, name: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Have the focus project's own worker make one Butler work change."""

        if self._butler_actions is None:
            raise CapabilityInputError(
                "Butler's own worker cannot send changes",
                reason="home_change_unavailable",
            )
        outcome = await self._butler_actions.run(
            self._project_id,
            ButlerAction(
                action=name, arguments=payload, home_turn_id=self._operator_turn_id
            ),
        )
        if outcome["state"] == "failed":
            from .runtime_butler_actions import raise_failed_change

            raise_failed_change(self._project_name, outcome["result"])
        if outcome["state"] == "accepted":
            return {
                "state": "accepted",
                "command_id": outcome["command_id"],
                "detail": (
                    f"Queued behind {self._project_name}'s current work; it runs "
                    "there within ten minutes or not at all. Read the project "
                    "again before reporting it done."
                ),
            }
        applied = outcome["result"].get("applied")
        return applied if isinstance(applied, dict) else {"result": applied}

    def plugins(self) -> list[AnalysisTool]:
        return self._gateway_plugins(
            self.search,
            self.describe,
            self.invoke,
            background=self._background_case_id is not None,
        )

    @classmethod
    def deferred_interactive_plugins(
        cls, create: Callable[[], Awaitable[ButlerCapabilities]]
    ) -> list[AnalysisTool]:
        """Build the turn's private action catalog only if it uses the gateway."""
        gateway: ButlerCapabilities | None = None
        lock = asyncio.Lock()

        async def resolve() -> ButlerCapabilities:
            nonlocal gateway
            if gateway is None:
                async with lock:
                    if gateway is None:
                        gateway = await create()
            return gateway

        async def search(arguments):
            return await (await resolve()).search(arguments)

        async def describe(arguments):
            return await (await resolve()).describe(arguments)

        async def invoke(arguments, *, change):
            return await (await resolve()).invoke(arguments, change=change)

        return cls._gateway_plugins(search, describe, invoke, background=False)

    @staticmethod
    def _gateway_plugins(
        search, describe, invoke, *, background: bool
    ) -> list[AnalysisTool]:
        descriptions = (
            (
                "nebula.capabilities.search",
                "Find Butler actions by intent: projects, selected-project chats and agents, goals, approvals, settings, help, or navigation. Empty query lists categories. Describe a match before invoking it.",
                _SEARCH_SCHEMA,
                RiskClass.LOCAL_READ,
                search,
            ),
            (
                "nebula.capabilities.describe",
                "Get one listed action's exact arguments, effects, and whether to call read or change.",
                _DESCRIBE_SCHEMA,
                RiskClass.LOCAL_READ,
                describe,
            ),
            (
                "nebula.capabilities.read",
                "Run one described read-only action against authoritative Core state for this selected project. Pass its exact operation and arguments.",
                _INVOKE_SCHEMA,
                RiskClass.LOCAL_READ,
                lambda args: invoke(args, change=False),
            ),
            (
                "nebula.capabilities.change",
                "Run one described project-scoped change under this project's standing Act authority. Core checks target, revision and permissions; report saved state accurately."
                if background
                else "Run one described project-scoped change only when the operator requested it. Core checks target, revision and permissions; report saved state or pending browser action accurately.",
                _INVOKE_SCHEMA,
                RiskClass.WORKSPACE_WRITE,
                lambda args: invoke(args, change=True),
            ),
        )
        return [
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
                handler,
            )
            for name, description, schema, risk, handler in descriptions
        ]


BUTLER_TOOL_NAMES = frozenset(
    {
        "nebula.capabilities.search",
        "nebula.capabilities.describe",
        "nebula.capabilities.read",
        "nebula.capabilities.change",
    }
)


async def record_supervisor_event(
    store: NebulaStore, project_id: str, entry: dict[str, Any]
) -> None:
    """Mirror one supervisor audit record into the project's Butler events."""

    from .butler_oversight import ButlerEventPayload, _append_project_event

    keys = (
        "tool",
        "host",
        "outcome",
        "exit_code",
        "rule",
        "duration_seconds",
        "stdout_sha256",
        "actor",
    )
    metrics = {
        key: (str(entry[key])[:200] if isinstance(entry[key], str) else entry[key])
        for key in keys
        if key in entry and isinstance(entry[key], (str, int, float, bool, type(None)))
    }
    summary = (
        f"Butler supervisor {entry.get('tool')} on {entry.get('host') or 'core'}: "
        f"{entry.get('outcome')}"
    )[:500]
    now = utc_now()
    async with store.transaction() as transaction:
        await _append_project_event(
            transaction,
            engagement_id=project_id,
            event_type="butler.supervisor_action",
            payload=ButlerEventPayload(
                project_id=project_id,
                source="core",
                actor_role="core",
                summary=summary,
                metrics=metrics,
                verification_state="core_observed",
            ),
            idempotency_key="butler-supervisor:"
            + hashlib.sha256(
                json.dumps(entry, sort_keys=True, default=str).encode()
            ).hexdigest(),
            now=now,
        )


def _log_writer_status_action() -> AnalysisTool:
    """Read-only health of Core's file log writer (log_writer_health)."""

    async def status(arguments: dict[str, Any]) -> dict[str, Any]:
        from .butler_supervisor_policy import SupervisorDisabled, load_policy
        from .log_writer_health import log_writer_status

        if not load_policy().enabled:
            raise SupervisorDisabled("Butler supervisor tools are switched off")
        return log_writer_status()

    return AnalysisTool(
        ToolSpec(
            name="nebula.supervisor.log_writer_status",
            description=(
                "Read the health of Core's file log writer: whether the writer "
                "thread is alive, when runtime.log last took the heartbeat, failed "
                "sinks, free space in the log directory and any open outage. Use "
                "it when runtime.log or errors.log look stale."
            ),
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "properties": {},
            },
            output_schema={"type": "object", "additionalProperties": True},
            risk_class=RiskClass.LOCAL_READ,
            idempotency=IdempotencyBehavior.SAFE,
        ),
        status,
    )


def _closure_review_actions(
    store: NebulaStore, work: Any, project_id: str, session_id: str
) -> list[AnalysisTool]:
    """Independent review and must-do resolution, pinned to one goal chat.

    A ``goal.completion_review_requested`` case needs these to settle the
    held completion, and a ``goal.blocked`` case to give a goal the review it
    blocked on. On a goal with no held completion the verdict is recorded and
    its must-dos are sent to the goal; nothing completes it. They stay off unless the operator's supervisor kill
    switch is on, and each refuses any goal but the case's own.
    """

    from .butler_independent_review import ButlerIndependentReview
    from .butler_review_gating import ButlerMustDoResolver
    from .butler_supervisor_policy import load_policy

    try:
        if not load_policy().enabled:
            return []
    except ValueError:
        # diagnostic-expected: a malformed host allowlist keeps the tools off.
        return []

    def pinned(plugin: AnalysisTool) -> AnalysisTool:
        async def handler(arguments: dict[str, Any]) -> dict[str, Any]:
            if arguments.get("session_id") != session_id:
                raise PermissionError(
                    "this closure review case may act only on its own goal "
                    f"chat {session_id}"
                )
            return await plugin._handler(arguments)

        return AnalysisTool(plugin.spec, handler)

    return [
        pinned(plugin)
        for plugin in (
            *ButlerIndependentReview(store, work, project_id).actions(),
            *ButlerMustDoResolver(store, work, project_id).actions(),
        )
    ]
