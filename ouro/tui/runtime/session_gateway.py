"""Shared engine operations for a terminal window."""

import asyncio
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, urlencode

import httpx
from rich.text import Text

from ouro.config import plugin_settings as plugins_api
from ouro.kernel.errors import ConflictError, MissingRecordError, PersistenceError
from ouro.kernel.message import MessageRecord
from ouro.kernel.ports.extensions import SkillPackage
from ouro.kernel.run import RunRecord
from ouro.kernel.task import TaskExecution, TaskRecord
from ouro.kernel.usage import UsageReport
from ouro.kernel.values import Json, JsonObject
from ouro.serialization import ApplicationStartupReport
from ouro.serialization.input import InputAttachment, InputFile, SourceHistory
from ouro.server.client import EngineClient
from ouro.tui.runtime import decoders as decode
from ouro.tui.runtime import models as m
from ouro.tui.runtime import status, stream
from ouro.tui.runtime.state import WindowSelection
from ouro.tui.runtime.stream import WindowStreams


def escape(identity: str) -> str:
    return quote(identity, safe="")


def session(sid: str) -> str:
    return "/v1/sessions/" + escape(sid)


class InputDeliveryUnknown(PersistenceError):
    """The engine could not confirm whether it accepted an input."""


@dataclass
class SessionGateway:
    selection: WindowSelection
    stream: WindowStreams
    _commands: tuple[plugins_api.PluginCommandView, ...] = ()

    @property
    def engine(self) -> EngineClient:
        return self.stream.engine

    async def capabilities(self) -> dict[str, Any]:
        return await self.engine.request("GET", "/v1/capabilities")

    async def declarations(self) -> tuple[SkillPackage, ...]:
        return await self.engine.declared_skills()

    async def startup_report(self) -> ApplicationStartupReport:
        return ApplicationStartupReport(**await self.engine.request("GET", "/v1/startup"))

    async def session_view(self, session_id: str) -> m.SessionView:
        return decode.read_session(await self.engine.request("GET", session(session_id)))

    async def list_sessions(
        self, *, include_subagents: bool = False, side_of: str | None = None
    ) -> tuple[m.SessionCatalogEntry, ...]:
        entries: list[m.SessionCatalogEntry] = []
        query = {"archived": "all"}
        if side_of:
            query["side_of"] = side_of
        offset = 0
        while True:
            query["offset"] = str(offset)
            page = await self.engine.request("GET", "/v1/sessions?" + urlencode(query))
            rows = map(decode.read_catalog_entry, page)
            entries.extend(row for row in rows if include_subagents or row.kind != "subagent")
            if len(page) < 100:
                return tuple(entries)
            offset += len(page)

    async def side_conversations(self, *sources: str) -> tuple[m.SessionCatalogEntry, ...]:
        queries = (self.list_sessions(side_of=s) for s in dict.fromkeys(sources))
        pages = await asyncio.gather(*queries)
        return tuple(item for page in pages for item in page)

    async def update_meta(self, sid: str, **changes: Any) -> None:
        await self.engine.request("PATCH", session(sid) + "/meta", **changes)
        if sid == self.selection.session_id and self.selection.archived:
            await self.set_session_archived(sid, archived=False)

    async def set_session_archived(self, session_id: str, *, archived: bool) -> None:
        await self.engine.request("PATCH", session(session_id) + "/ui", archived=archived)
        if self.selection.session_id == session_id:
            self.selection.archived = archived

    async def rename_session(self, sid: str, title: str) -> str:
        ui = await self.engine.request(
            "PATCH", session(sid) + "/ui", title=title, title_source="user"
        )
        return str(ui["title"])

    async def deletion_scope(self, session_id: str) -> tuple[str, ...]:
        return await self.engine.tree_members(session_id, from_catalog=True)

    async def delete_session(
        self, session_id: str, *, confirmed: tuple[str, ...] | None = None
    ) -> tuple[str, ...]:
        try:
            if confirmed is None:
                confirmed = await self.deletion_scope(session_id)
            url = session(session_id) + "/trash"
            result = await self.engine.request("POST", url, confirmed=confirmed, from_catalog=True)
        except MissingRecordError:
            return ()
        removed = tuple(result["session_ids"])
        if self.selection.session_id in removed:
            self.selection.clear()
        return removed

    async def branch_session(self, message_id: str | None = None) -> m.SessionBranchResult:
        sid = self.selection.require_session()
        return await self._fork(sid, point=message_id, before_input=message_id is not None)

    async def _fork(self, sid: str, **options: Any) -> m.SessionBranchResult:
        data = await self.engine.request("POST", session(sid) + "/fork", **options)
        return decode.read_branch(data)

    async def create_side_conversation(self) -> m.SessionBranchResult:
        sid = self.selection.require_session()
        visited = set()
        while sid not in visited:
            visited.add(sid)
            parent = (await self.session_view(sid)).side_source_id
            if not parent:
                return await self._fork(sid, kind="side")
            sid = parent
        raise PersistenceError("The side conversation's source chain contains a cycle.")

    async def source_progress(self, sid: str, budget: int) -> SourceHistory | None:
        data = await self.engine.request("GET", session(sid) + f"/source-progress?budget={budget}")
        return SourceHistory(**data) if data else None

    async def message(self, session_id: str, message_id: str) -> MessageRecord:
        url = session(session_id) + "/messages?" + urlencode({"message_id": message_id})
        page = await self.engine.request("GET", url)
        if not page["messages"]:
            raise MissingRecordError(message_id)
        return decode.read_message(page["messages"][0])

    async def history_window(
        self, session_id: str, *, before: int, history_epoch: int
    ) -> m.SessionHistoryWindow:
        base = session(session_id)
        result = await self.engine.request(
            "GET", base + f"/messages?before_seq={before}&limit=200&view=conversation"
        )
        page = result.get("history", result)
        if page["history_epoch"] != history_epoch:
            raise ConflictError("The conversation history changed")
        if "history" in result:
            return decode.read_history(session_id, page, result["runs"], result["compactions"])
        # A running v1 engine from before the window started may only return the page.
        ids = {row["run_id"] for row in page["messages"] if row["run_id"]}
        requests = (self.engine.request("GET", base + "/runs/" + escape(rid)) for rid in ids)
        summaries, *runs = await asyncio.gather(
            self.engine.request("GET", base + "/summaries"), *requests
        )
        return decode.read_history(session_id, page, runs, summaries)

    async def session_context_preview(self, session_id: str) -> Text | None:
        data = await self.engine.request("GET", session(session_id) + "/context")
        if not data["context_status"]:
            return None
        response = decode.read_message(data["response"]) if data.get("response") else None
        return status.format_context_preview(data["provider_context"], response)

    async def session_summaries(self, session_id: str) -> tuple[m.SessionSummary, ...]:
        current, rows = await asyncio.gather(
            self.session_view(session_id),
            self.engine.request("GET", session(session_id) + "/summaries"),
        )
        return tuple(decode.read_summary(row, current.active_compaction_id) for row in rows)

    async def release_input_resources(self, identity: str, retain: tuple[str, ...]) -> None:
        await self.engine.request("POST", session(identity) + "/resources/release", retain=retain)

    async def import_attachments(
        self,
        paths: tuple[Path, ...],
        *,
        target_id: str,
        welcome_draft: bool,
        on_error: Callable[[str], None],
    ) -> tuple[InputAttachment, ...]:
        epoch = None if welcome_draft else (await self.session_view(target_id)).history_epoch
        url = session(target_id) + "/resources/import"
        options = dict(prepared=welcome_draft, history_epoch=epoch)
        imported = []
        for path in paths:
            try:
                ref = await self.engine.request("POST", url, path=str(path.absolute()), **options)
                imported.append(InputAttachment(resource_id=ref["resource_id"], name=ref["name"]))
            except (OSError, ValueError, httpx.HTTPError) as exc:
                on_error(f"{path.name}: {exc}")
        if epoch is not None and (await self.session_view(target_id)).history_epoch != epoch:
            raise ConflictError("Session history changed while importing attachments")
        return tuple(imported)

    async def input_attachments(
        self, session_id: str, resource_ids: tuple[str, ...]
    ) -> tuple[InputFile, ...]:
        if not resource_ids:
            return ()
        url = session(session_id) + "/resources"
        query = urlencode({"ids": ",".join(resource_ids)})
        # Keep the unfiltered request for selections beyond the HTTP header budget.
        if len(query) < 60 * 1024:
            url += "?" + query
        rows = await self.engine.request("GET", url)
        names = {r["resource_id"]: r["name"] for r in rows}
        return tuple(InputAttachment(resource_id=r, name=names[r]) for r in resource_ids)

    async def input_accepted(self, session_id: str, input_id: str) -> bool:
        try:
            url = session(session_id) + "/inputs/" + escape(input_id)
            receipt = await self.engine.request("GET", url)
        except MissingRecordError:
            return False
        return receipt["status"] != "cancelled"

    async def submit_input(
        self, sid: str, iid: str, body: JsonObject, create: JsonObject | None, **options: Any
    ) -> None:
        try:
            if create is None:
                url = session(sid) + "/inputs"
                options["payload"] = body
            else:
                url = "/v1/sessions"
                options.update(create, session_id=sid, input=body)
            await self.engine.request("POST", url, input_id=iid, **options)
        except OSError, httpx.TransportError:
            try:
                delivered = await self.input_accepted(sid, iid)
            except (OSError, httpx.TransportError) as exc:
                raise InputDeliveryUnknown(str(exc)) from exc
            if not delivered:
                raise

    async def queued_user_inputs(self, session_id: str | None = None) -> tuple[m.QueuedInput, ...]:
        url = session(session_id or self.selection.require_session()) + "/inputs"
        return decode.read_inputs(await self.engine.request("GET", url))

    async def cancel_queued_user_input(self, input_id: str) -> bool:
        url = session(self.selection.require_session()) + "/inputs/" + escape(input_id)
        return bool((await self.engine.request("DELETE", url))["cancelled"])

    async def continue_session(self, session_id: str) -> m.RunResult:
        outcome = await self.engine.request("POST", session(session_id) + "/continue")
        return decode.read_result(outcome)

    async def abort(self) -> RunRecord | None:
        sid = self.selection.session_id
        if not sid or not (rid := (await self.session_view(sid)).active_run_id):
            return None
        url = session(sid) + "/runs/" + escape(rid) + "/abort"
        return decode.read_run(await self.engine.request("POST", url))

    async def _resolve(self, item: m.PendingInteraction, answer: JsonObject) -> RunRecord | None:
        sid = item.session_id
        url = session(sid) + "/interactions/" + escape(item.tool_call_id) + "/resolve"
        row = await self.engine.request("POST", url, **decode.interaction_payload(item, answer))
        return None if item.delegation_id else decode.read_run(row)

    async def resolve_approval(
        self, *, interaction: m.PendingInteraction, approved: bool, reason: str = "User rejected"
    ) -> RunRecord | None:
        return await self._resolve(interaction, {"approved": approved, "reason": reason})

    async def answer(self, *, interaction: m.PendingInteraction, answer: Json) -> RunRecord | None:
        response: JsonObject = dict(kind="answer", value=answer, resolved_by="user")
        return await self._resolve(interaction, response)

    async def agent_interactions(self) -> tuple[m.PendingInteraction, ...]:
        sid = self.selection.session_id
        if not sid:
            return ()
        data = await self.engine.request("GET", f"/v1/agents/{escape(sid)}/interactions")
        return tuple(map(stream.project_agent_interaction, data))

    async def resolve_agent_navigation(
        self, parent: str, run: str, call: str, batch: str | None = None
    ) -> m.AgentTreeNode | None:
        query = {"run": run, "call": call}
        if batch:
            query["batch"] = batch
        url = f"/v1/agents/{escape(parent)}/navigation?{urlencode(query)}"
        row = await self.engine.request("GET", url)
        return decode.read_node(row) if row else None

    async def tasks(self, *, offset: int = 0) -> tuple[TaskRecord, ...]:
        rows = await self.engine.request("GET", f"/v1/tasks?limit=100&offset={offset}")
        return tuple(map(decode.read_task, rows))

    async def task_status(self) -> tuple[m.TaskCounts, str | None]:
        try:
            return m.TaskCounts(**await self.engine.request("GET", "/v1/tasks/counts")), None
        except (PersistenceError, ValueError) as exc:
            return m.TaskCounts(), str(exc)

    async def task(self, task_id: str) -> TaskRecord:
        return decode.read_task(await self.engine.request("GET", "/v1/tasks/" + escape(task_id)))

    async def save_task(
        self, configuration: m.TaskConfiguration, *, existing: TaskRecord | None = None
    ) -> TaskRecord:
        data = decode.task_payload(configuration)
        if existing:
            return await self._patch_task(existing, configuration=data)
        return decode.read_task(await self.engine.request("POST", "/v1/tasks", **data))

    async def _patch_task(self, task: TaskRecord, **changes: Any) -> TaskRecord:
        url = "/v1/tasks/" + escape(task.task_id)
        row = await self.engine.request("PATCH", url, revision=task.revision, **changes)
        return decode.read_task(row)

    async def set_task_enabled(self, task: TaskRecord, enabled: bool) -> TaskRecord:
        return await self._patch_task(task, enabled=enabled)

    async def delete_task(self, task: TaskRecord) -> None:
        url = "/v1/tasks/" + escape(task.task_id)
        await self.engine.request("DELETE", url, revision=task.revision)

    async def task_executions(self, task_id: str) -> tuple[TaskExecution, ...]:
        rows = await self.engine.request("GET", f"/v1/tasks/{escape(task_id)}/executions")
        return tuple(map(decode.read_execution, rows))

    async def interrupt_task(self, task: TaskRecord) -> None:
        if task.active_execution_id:
            url = f"/v1/tasks/{escape(task.task_id)}/interrupt"
            await self.engine.request("POST", url, execution_id=task.active_execution_id)

    def mcp_servers(self) -> tuple[m.McpServerStatus, ...]:
        return self.stream.servers

    def plugin_commands(self) -> tuple[plugins_api.PluginCommandView, ...]:
        return self._commands

    async def save_mcp(self, server_id: str | None, **update: Any) -> str:
        saved = await self.engine.request("POST", "/v1/mcp", server_id=server_id, update=update)
        await self.stream.refresh_mcp()
        self.selection.changed()
        return saved

    async def remove_mcp_configuration(self, server_id: str) -> None:
        await self.engine.request("DELETE", "/v1/mcp/" + escape(server_id))
        self.stream.servers = tuple(
            row for row in self.stream.servers if row.server_id != server_id
        )
        self.selection.changed()

    async def mcp_control(self, server_id: str, action: str) -> m.McpServerStatus:
        row = await self.engine.request("POST", f"/v1/mcp/{escape(server_id)}/{action}")
        self.selection.changed()
        return m.McpServerStatus(**row)

    async def compact(self) -> None:
        url = session(self.selection.require_session()) + "/compact"
        run = (await self.engine.request("POST", url))["run"]
        if run["termination_reason"] == "failed":
            raise ValueError(run["error"])

    async def plugins(self) -> tuple[plugins_api.InstalledPlugin, ...]:
        rows = await self.engine.request("GET", "/v1/plugins")
        return tuple(plugins_api.InstalledPlugin(**row) for row in rows)

    async def plugin(self, plugin_id: str) -> plugins_api.InstalledPlugin:
        row = await self.engine.request("GET", "/v1/plugins/" + escape(plugin_id))
        return plugins_api.InstalledPlugin(**row)

    async def install_plugin(
        self, draft: m.TuiPluginInstallConfiguration, *, owner: str | None = None
    ) -> plugins_api.PluginActionResult:
        update = owner is not None
        row = await self.engine.publish_plugin(owner=owner, update=update, **asdict(draft))
        await self.refresh_commands()
        return plugins_api.PluginActionResult(plugin_id=row["name"], status=row["status"])

    async def plugin_configuration(self, plugin_id: str) -> plugins_api.PluginConfigurationView:
        url = f"/v1/plugins/{escape(plugin_id)}/configuration"
        return plugins_api.PluginConfigurationView(**await self.engine.request("GET", url))

    async def preview_plugin_configuration(
        self, candidate: plugins_api.PluginConfigurationCandidate
    ) -> plugins_api.PluginConfigurationPreview:
        url = f"/v1/plugins/{escape(candidate.plugin_id)}/preview"
        body = candidate.model_dump(mode="json", context={"include_secrets": True})
        return decode.plugin_preview(candidate, await self.engine.request("POST", url, **body))

    async def configure_plugin(
        self, candidate: plugins_api.PluginConfigurationCandidate
    ) -> plugins_api.PluginConfigurationResult:
        body = candidate.model_dump(mode="json", context={"include_secrets": True})
        url = "/v1/plugins/" + escape(candidate.plugin_id)
        changes = dict(config=body["values"], credential_refs=body["credential_refs"])
        row = await self.engine.request("PATCH", url, revision=candidate.revision, **changes)
        await self.refresh_commands()
        return decode.plugin_result(row)

    async def plugin_operation(
        self, action: Literal["enable", "disable", "restart", "remove"], plugin_id: str
    ) -> plugins_api.PluginActionResult:
        url = "/v1/plugins/" + escape(plugin_id)
        if action == "remove":
            await self.engine.request("DELETE", url)
            state = "removed"
        elif action == "restart":
            state = (await self.engine.request("POST", url + "/restart"))["status"]
        else:
            state = (await self.engine.request("PATCH", url, enabled=action == "enable"))["status"]
        await self.refresh_commands()
        return plugins_api.PluginActionResult(plugin_id=plugin_id, status=state)

    async def refresh_commands(self, *, notify: bool = True) -> None:
        rows = await self.engine.request("GET", "/v1/plugins/commands")
        self._commands = tuple(plugins_api.PluginCommandView(**row) for row in rows)
        if notify:
            self.selection.changed()

    async def execute_plugin_command(
        self, selector: str, argument: str, *, on_submitted: Callable[[], None] | None = None
    ) -> m.TuiPluginCommandExecution | None:
        command = next((c for c in self._commands if selector in (c.name, c.command_id)), None)
        if command is None:
            return None
        view = self.selection
        sid = view.session_id
        if not sid and command.requires_session:
            revision = view.revision
            title = " ".join(argument.split())[:60] or None
            data = await self.engine.request("POST", "/v1/sessions", title=title, **view.options())
            sid = str(data["meta"]["session_id"])
            if revision == view.revision:
                view.session_id, view.model_route = sid, None
        base = session(sid) if sid else "/v1/plugins"
        url = base + "/commands/" + escape(command.name)
        result = await self.engine.request("POST", url, argument=argument, workspace=view.workspace)
        if on_submitted:
            on_submitted()
        runs = await self.stream.follow_command(sid, result.get("input_ids", ()))
        return decode.command_result(result, runs)

    async def usage_summary(self) -> UsageReport:
        return decode.read_usage(await self.engine.request("GET", "/v1/usage/daily"))
