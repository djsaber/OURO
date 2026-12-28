"""Decode engine records and assemble request payloads."""

from dataclasses import asdict, fields
from datetime import datetime, time
from typing import Any

from ouro.config import plugin_settings as plugin
from ouro.config.endpoints import EndpointOptions
from ouro.config.views import MCPServerConfigView, PermissionConfigView
from ouro.kernel.context import ContextBudget
from ouro.kernel.message import MessageRecord
from ouro.kernel.reasoning import ReasoningRequest
from ouro.kernel.run import RunBudget, RunRecord
from ouro.kernel.schedule import TaskSchedule
from ouro.kernel.session import SessionLineage
from ouro.kernel.task import AgentTaskTarget, TaskExecution, TaskRecord
from ouro.kernel.usage import UsageReport, UsageSummary
from ouro.serialization.input import InputAttachment, InputFile, InputSkillReference, SourceHistory
from ouro.tui.runtime.models import (
    AgentInteractionSummary,
    AgentTreeNode,
    AgentTreeSnapshot,
    CompactionRecord,
    ContextMetrics,
    PendingInteraction,
    QueuedInput,
    RunResult,
    SessionBranchResult,
    SessionCatalogEntry,
    SessionHistoryWindow,
    SessionSummary,
    SessionView,
    TaskConfiguration,
    TuiEndpointConfiguration,
    TuiMCPServerConfiguration,
    TuiPluginCommandExecution,
    TuiToolConfiguration,
)


def timestamp(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def read_message(row: dict[str, Any]) -> MessageRecord:
    return MessageRecord(
        role=row["role"],
        content=row["content"],
        message_id=row["message_id"],
        seq=row["seq"],
        run_id=row["run_id"],
        turn_id=row["turn_id"],
        reasoning_text=row["reasoning_text"],
        continuation=row["continuation"],
        meta=row["meta"],
        input_id=row["input_id"],
        resource_ids=tuple(row["resource_ids"]),
        created_at=datetime.fromisoformat(row["created_at"]),
    )


def read_run(row: dict[str, Any]) -> RunRecord:
    return RunRecord(
        session_id=row["session_id"],
        history_epoch=row["history_epoch"],
        run_id=row["run_id"],
        kind=row["kind"],
        origin=row["origin"],
        driver_id=row["driver_id"],
        status=row["status"],
        suspend_reason=row["suspend_reason"],
        termination_reason=row["termination_reason"],
        abort_requested=row["abort_requested"],
        budget=RunBudget(**row["budget"]) if row["budget"] else None,
        checkpoint=row["checkpoint"],
        error=row["error"],
        created_at=datetime.fromisoformat(row["created_at"]),
        updated_at=datetime.fromisoformat(row["updated_at"]),
    )


def read_session(row: dict[str, Any]) -> SessionView:
    meta, ui, state = row["meta"], row["ui"], row["state"]
    return SessionView(
        session_id=meta["session_id"],
        kind=meta["kind"],
        root_session_id=meta["root_session_id"],
        parent_session_id=meta["parent_session_id"],
        delegation_id=meta["delegation_id"],
        namespace=meta["namespace"],
        workspace=meta["workspace"],
        model_route=meta["model_route"],
        reasoning=ReasoningRequest(**meta["reasoning"]),
        approval_mode=meta["approval_mode"],
        unattended=bool(meta["unattended"]),
        lineage=SessionLineage(**row["lineage"]) if row.get("lineage") else None,
        title=ui["title"],
        title_source=ui["title_source"],
        archived=ui["archived"],
        pinned=ui["pinned"],
        status=state["status"],
        history_epoch=state["history_epoch"],
        active_run_id=state["active_run_id"],
        active_compaction_id=state["active_compaction_id"],
        active_modes=tuple(v["mode_id"] for v in row["modes"]["modes"]),
        created_at=timestamp(meta["created_at"]),
        updated_at=timestamp(state["updated_at"]),
    )


def read_catalog_entry(row: dict[str, Any]) -> SessionCatalogEntry:
    if "catalog_error" in row:
        return SessionCatalogEntry(
            session_id=row["session_id"],
            title=row["title"],
            catalog_error=row["catalog_error"],
            catalog_status="unavailable",
            kind=row["session_kind"] or "primary",
            namespace=row["namespace"] or "default",
            archived=row["archived"],
            root_session_id=row["root_session_id"] or "",
        )
    meta, ui = row["meta"], row["ui"]
    return SessionCatalogEntry(
        session_id=row["session_id"],
        title=row["title"],
        kind=meta["kind"],
        namespace=meta["namespace"],
        root_session_id=meta["root_session_id"],
        parent_session_id=meta["parent_session_id"],
        delegation_id=meta["delegation_id"],
        lineage=SessionLineage(**row["lineage"]) if row.get("lineage") else None,
        workspace=meta["workspace"],
        model_route=meta["model_route"],
        title_source=ui["title_source"],
        pinned=row["pinned"],
        archived=ui["archived"],
        tags=tuple(ui["tags"]),
        status=row["status"],
        catalog_status=row["catalog_status"],
        active_run_id=row["active_run_id"],
        recent_run_id=row["recent_run_id"],
        created_at=timestamp(meta["created_at"]),
        updated_at=timestamp(row["updated_at"]),
        last_activity_at=timestamp(row["last_activity_at"]),
        message_count=row["message_count"],
        run_count=row["run_count"],
        resource_count=row["resource_count"],
        last_message_preview=row["last_message_preview"],
    )


def read_inputs(rows: list[dict[str, Any]]) -> tuple[QueuedInput, ...]:
    return tuple(
        QueuedInput(
            item["input_id"],
            item["payload"],
            item["mode"],
            datetime.fromisoformat(item["created_at"]),
        )
        for item in rows
        if item["source"] == "user"
    )


def read_compactions(
    rows: list[dict[str, Any]], messages: tuple[MessageRecord, ...]
) -> tuple[CompactionRecord, ...]:
    if not rows:
        return ()
    visible = {m.message_id for m in messages}
    return tuple(
        CompactionRecord(
            compaction_id=row["compaction_id"],
            through_message_id=row["through_message_id"],
            covered_message_count=row["covered_message_count"],
            estimated_tokens_before=row["estimated_tokens_before"],
            metrics_after=row["metrics_after"],
            duration_seconds=row["duration_seconds"],
        )
        for row in rows
        if row["through_message_id"] in visible
    )


def read_node(row: dict[str, Any]) -> AgentTreeNode:
    return AgentTreeNode(
        revision=row["revision"],
        delegation_id=row["delegation_id"],
        root_session_id=row["root_session_id"],
        session_id=row["session_id"],
        parent_session_id=row["parent_session_id"],
        parent_run_id=row["parent_run_id"],
        child_run_id=row["child_run_id"],
        parent_batch_id=row["parent_batch_id"],
        parent_tool_call_id=row["parent_tool_call_id"],
        agent_id=row["agent_id"],
        agent_name=row["agent_name"],
        nickname=row["nickname"],
        task_description=row["task_description"],
        status=row["status"],
        execution_mode=row["execution_mode"],
        control_state=row["control_state"],
        delivery_status=row["delivery_status"],
        usage=UsageSummary(**row["usage"]),
        budget=RunBudget(**row["budget"]),
        pending_interactions=tuple(
            AgentInteractionSummary(**i) for i in row["pending_interactions"]
        ),
    )


def read_tree(row: dict[str, Any]) -> AgentTreeSnapshot:
    return AgentTreeSnapshot(
        root_session_id=row["root_session_id"],
        revision=row["revision"],
        nodes=tuple(read_node(n) for n in row["nodes"]),
        root_usage=UsageSummary(**row["root_usage"]),
        active_count=row["active_count"],
        waiting_count=row["waiting_count"],
        terminal_count=row["terminal_count"],
        pending_interaction_count=row["pending_interaction_count"],
    )


def read_task(row: dict[str, Any]) -> TaskRecord:
    schedule = row["schedule"]
    return TaskRecord(
        task_id=row["task_id"],
        revision=row["revision"],
        title=row["title"],
        schedule=TaskSchedule(
            frequency=schedule["frequency"],
            starts_at=datetime.fromisoformat(schedule["starts_at"]),
            ends_at=timestamp(schedule["ends_at"]),
            timezone=schedule["timezone"],
            at=time.fromisoformat(schedule["at"]),
            interval=schedule["interval"],
            unit=schedule["unit"],
            weekdays=tuple(schedule["weekdays"]),
            month_day=schedule["month_day"],
        ),
        target=AgentTaskTarget(**row["target"]),
        enabled=row["enabled"],
        status=row["status"],
        created_at=datetime.fromisoformat(row["created_at"]),
        updated_at=datetime.fromisoformat(row["updated_at"]),
        next_run_at=timestamp(row["next_run_at"]),
        session_id=row["session_id"],
        active_execution_id=row["active_execution_id"],
        last_execution_id=row["last_execution_id"],
        error=row["error"],
    )


def read_execution(row: dict[str, Any]) -> TaskExecution:
    return TaskExecution(
        task_id=row["task_id"],
        execution_id=row["execution_id"],
        scheduled_at=datetime.fromisoformat(row["scheduled_at"]),
        session_id=row["session_id"],
        run_id=row["run_id"],
        status=row["status"],
        result=row["result"],
        task_revision=row["task_revision"],
        claimed_at=datetime.fromisoformat(row["claimed_at"]),
        cancel_requested=row["cancel_requested"],
        awaiting_approval=row["awaiting_approval"],
        error=row["error"],
        ended_at=timestamp(row["ended_at"]),
        target=AgentTaskTarget(**row["target"]) if row["target"] else None,
    )


def tool_options(
    catalog: dict[str, Any],
    permissions: PermissionConfigView,
    mcp_servers: tuple[MCPServerConfigView, ...] = (),
) -> tuple[TuiToolConfiguration, ...]:
    definitions = {item["name"]: item for item in catalog["tools"]}
    servers_by_id = {server.server_id: server for server in mcp_servers}
    configured_overrides = permissions.tools
    builtins = set(catalog["builtin_packages"])
    items: list[TuiToolConfiguration] = []
    seen_identities: set[str] = set()
    seen_mcp_tools: set[tuple[str, str]] = set()
    for name in sorted(definitions):
        definition = definitions[name]
        identity = definition.get("identity") or name
        seen_identities.add(identity)
        owner = definition["owner_id"]
        source = definition["source"]
        if source == "extension":
            source = "builtin_plugin" if owner in builtins else "user_plugin"
        metadata = definition.get("metadata")
        meta = metadata if isinstance(metadata, dict) else {}
        effect = definition["execution_effect"]
        mcp_server_id = (
            meta.get("mcp_server_id")
            if source == "mcp" and owner is None and isinstance(meta.get("mcp_server_id"), str)
            else None
        )
        mcp_tool_name = (
            meta.get("mcp_tool_name")
            if mcp_server_id is not None and isinstance(meta.get("mcp_tool_name"), str)
            else None
        )
        server = servers_by_id.get(mcp_server_id) if mcp_server_id is not None else None
        if server is not None and mcp_tool_name is not None:
            seen_mcp_tools.add((server.server_id, mcp_tool_name))
            policy_override = server.tool_policy_overrides.get(mcp_tool_name)
            mcp_server_policy_override = server.policy
        else:
            policy_override = configured_overrides.get(identity)
            mcp_server_policy_override = None
        items.append(
            TuiToolConfiguration(
                name=name,
                display_name=definition["display_name"] or name,
                source=source,
                effect=effect,
                plugin_id=owner,
                plugin_name=owner,
                plugin_policy_override=permissions.plugins.get(owner) if owner else None,
                policy_override=policy_override,
                identity=identity,
                ptc_by_default=definition.get("ptc_by_default", True),
                mcp_server_id=mcp_server_id,
                mcp_tool_name=mcp_tool_name,
                mcp_server_policy_override=mcp_server_policy_override,
            )
        )
    for identity in sorted(configured_overrides):
        if identity in seen_identities:
            continue
        # Validated policy keys are either ouro.host/tools/... or owner:tool.
        owner = identity.partition(":")[0] if ":" in identity else None
        items.append(
            TuiToolConfiguration(
                name=identity,
                display_name=identity,
                source="unavailable",
                effect="unknown",
                plugin_id=owner,
                plugin_name=owner,
                plugin_policy_override=permissions.plugins.get(owner) if owner else None,
                policy_override=configured_overrides[identity],
                available=False,
                identity=identity,
            )
        )
    for server in sorted(mcp_servers, key=lambda item: (item.name.casefold(), item.server_id)):
        for remote_name in sorted(server.tool_policy_overrides):
            if (server.server_id, remote_name) in seen_mcp_tools:
                continue
            synthetic_name = f"{server.server_id}__{remote_name}"
            items.append(
                TuiToolConfiguration(
                    name=synthetic_name,
                    display_name=f"{server.name}: {remote_name}",
                    source="unavailable",
                    effect="unknown",
                    plugin_id=None,
                    plugin_name=None,
                    plugin_policy_override=None,
                    policy_override=server.tool_policy_overrides[remote_name],
                    available=False,
                    identity=f"ouro.host/tools/{synthetic_name}",
                    mcp_server_id=server.server_id,
                    mcp_tool_name=remote_name,
                    mcp_server_policy_override=server.policy,
                )
            )
    return tuple(items)


def read_branch(data: dict[str, Any]) -> SessionBranchResult:
    return SessionBranchResult(
        session=read_session(data["session"]),
        source_session_id=data["source_session_id"],
        source_message_id=data["source_message_id"],
        message_id_map=data["message_id_map"],
    )


def read_result(data: dict[str, Any]) -> RunResult:
    return RunResult(
        run=read_run(data["run"]),
        final_text=data["final_text"],
        had_tool_error=data["had_tool_error"],
        usage=data["usage"],
    )


def command_result(data: dict[str, Any], runs: tuple[RunResult, ...]) -> TuiPluginCommandExecution:
    return TuiPluginCommandExecution(
        data.get("content", ""), data.get("data", {}), data.get("command_notice"), runs
    )


def read_summary(row: dict[str, Any], active_id: str | None) -> SessionSummary:
    return SessionSummary(
        session_id=row["session_id"],
        compaction_id=row["compaction_id"],
        created_at=datetime.fromisoformat(row["created_at"]),
        trigger=row["trigger"],
        summary=row["summary"],
        active=row["compaction_id"] == active_id,
    )


def plugin_preview(
    candidate: plugin.PluginConfigurationCandidate, row: dict[str, Any]
) -> plugin.PluginConfigurationPreview:
    return plugin.PluginConfigurationPreview(
        candidate=candidate.model_copy(update={"values": row["values"]}),
        valid=row["valid"],
        changed=row["changed"],
        issues=row["issues"],
    )


def plugin_result(row: dict[str, Any]) -> plugin.PluginConfigurationResult:
    return plugin.PluginConfigurationResult(
        outcome="unchanged" if not row["changed"] else "published" if row["enabled"] else "saved",
        status=row["status"],
    )


def input_payload(
    prompt: str,
    resource_refs: tuple[str, ...],
    attachments: tuple[InputFile, ...],
    skill_invocations: tuple[InputSkillReference, ...],
    activations: list[dict[str, Any]],
    history: SourceHistory | None,
) -> dict[str, Any]:
    ids = list(
        dict.fromkeys(
            (
                *resource_refs,
                *(f.resource_id for f in attachments if isinstance(f, InputAttachment)),
            )
        )
    )
    body: dict[str, Any] = {
        "text": prompt,
        "resource_ids": ids,
        "attachments": [f.model_dump(mode="json") for f in attachments],
        "skills": [s.model_dump(mode="json") for s in skill_invocations],
    }
    content: list[dict[str, Any]] = [{"type": "text", "text": prompt}] if prompt else []
    if history:
        body["source_history"] = history.model_dump(mode="json")
        content.insert(
            0,
            {"type": "text", "text": "\n".join(entry.text for entry in history.entries)},
        )
    content.extend(activations)
    if content:
        body["content"] = content
    return body


def read_history(
    session_id: str,
    page: dict[str, Any],
    runs: list[dict[str, Any]],
    summaries: list[dict[str, Any]],
) -> SessionHistoryWindow:
    messages = tuple(map(read_message, page["messages"]))
    return SessionHistoryWindow(
        session_id=session_id,
        history_epoch=page["history_epoch"],
        messages=messages,
        runs=tuple(map(read_run, runs)),
        compactions=read_compactions(summaries, messages),
        next_before_seq=page["next_before_seq"],
    )


def read_usage(report: dict[str, Any]) -> UsageReport:
    days = {day: UsageSummary(**values) for day, values in report["days"].items()}
    return UsageReport(UsageSummary(**report["totals"]), by_day=days)


def read_metrics(row: dict[str, Any]) -> ContextMetrics:
    budget = row.get("budget")
    return ContextMetrics(
        row["estimated_input_tokens"],
        row["estimated_fixed_tokens"],
        ContextBudget(**budget) if budget else None,
    )


def task_payload(draft: TaskConfiguration) -> dict[str, Any]:
    schedule = asdict(draft.schedule)
    for key in ("starts_at", "ends_at", "at"):
        if schedule[key] is not None:
            schedule[key] = schedule[key].isoformat()
    return {"title": draft.title, "target": asdict(draft.target), "schedule": schedule}


def endpoint_options(draft: TuiEndpointConfiguration) -> EndpointOptions:
    changes: EndpointOptions = {
        "display_name": draft.display_name,
        "context_window": draft.context_window,
        "max_output_tokens": draft.max_output_tokens,
        "supports_tools": draft.supports_tools,
        "supports_image_input": draft.supports_image_input,
        "supports_audio_input": draft.supports_audio_input,
        "supports_video_input": draft.supports_video_input,
        "supports_inline_system_messages": draft.supports_inline_system_messages,
        "supports_streaming": draft.supports_streaming,
        "supports_structured_output": draft.supports_structured_output,
        "reasoning_text_field": draft.reasoning_text_field,
    }
    if draft.reasoning is not None:
        changes["reasoning"] = draft.reasoning
    if draft.request_options is not None:
        changes["request_options"] = draft.request_options
    return changes


def mcp_options(draft: TuiMCPServerConfiguration) -> dict[str, Any]:
    from ouro.mcp import MCPServerConfigUpdate

    values: dict[str, Any] = {
        f.name: getattr(draft, f.name)
        for f in fields(draft)
        if f.name not in {"target", "server_id"}
        and (f.name == "policy" or getattr(draft, f.name) is not None)
    }
    if draft.target is not None:
        values["command" if draft.transport == "stdio" else "url"] = draft.target
    return MCPServerConfigUpdate(**values).model_dump(mode="json", exclude_unset=True)


def interaction_payload(item: PendingInteraction, answer: dict[str, Any]) -> dict[str, Any]:
    return dict(
        run_id=item.run_id,
        batch_id=item.batch_id,
        attempt=item.attempt,
        wait_id=item.wait_id,
        answer=answer,
    )
