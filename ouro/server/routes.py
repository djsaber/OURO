"""Map local HTTP requests onto engine use cases."""

import asyncio
import mimetypes
from contextlib import closing
from dataclasses import asdict, replace
from datetime import datetime, time
from pathlib import Path
from typing import Any, cast

from ouro.app.engine import OuroEngine
from ouro.kernel.errors import MissingRecordError
from ouro.kernel.schedule import TaskSchedule
from ouro.kernel.session import (
    HistoryEdit,
    QueuedInput,
    SessionFork,
    SessionListQuery,
    SessionMeta,
    SessionMetaPatch,
    SessionUiMeta,
    SessionUiMetaPatch,
)
from ouro.kernel.task import AgentTaskTarget
from ouro.kernel.tool import ToolCallRecord
from ouro.kernel.values import new_id


def _visible_call(call: ToolCallRecord) -> dict[str, Any]:
    return asdict(replace(call, interaction=call.public_interaction)) | {"wait_id": call.wait_id}


def submission(
    engine: OuroEngine, session: SessionMeta | str, payload: dict[str, Any], body: dict[str, Any]
) -> QueuedInput:
    if body.get("provider_options") or body.get("system_prompt") is not None:
        meta = engine.sessions.get(session).meta if isinstance(session, str) else session
        route = engine.settings.invocation_route(
            meta.model_route or "default",
            body.get("provider_options", {}),
            body.get("system_prompt"),
        )
        payload = payload | {"model_route": route}
    return QueuedInput(
        payload, input_id=body.get("input_id") or new_id(), mode=body.get("mode", "follow_up")
    )


def task_config(body: dict[str, Any]) -> tuple[str, TaskSchedule, AgentTaskTarget]:
    data = body["schedule"].copy()
    data["starts_at"] = datetime.fromisoformat(data["starts_at"])
    data["ends_at"] = datetime.fromisoformat(data["ends_at"]) if data.get("ends_at") else None
    data["weekdays"] = tuple(data.get("weekdays", ()))
    data["at"] = time.fromisoformat(data.get("at", "09:00"))
    target = body["target"].copy()
    if target.pop("kind", "agent") != "agent":
        raise ValueError("task target must be an agent")
    agent = AgentTaskTarget(**target)
    title = body.get("title") or " ".join(agent.prompt.split())[:60]
    return title, TaskSchedule(**data), agent


async def dispatch(
    engine: OuroEngine, method: str, path: list[str], body: dict[str, Any], query: dict[str, str]
) -> Any:
    sessions = engine.sessions
    match method, path:
        case "POST", ["v1", "mcp"]:
            saved = await engine.settings.mcp.save(body.get("server_id"), body["update"])
            return saved["server_id"]
        case "POST", ["v1", "mcp", "by-name", name]:
            saved = await engine.settings.mcp.save(name, body["update"], by_name=True)
            return {k: v for k, v in saved.items() if k not in {"server_id", "metadata"}}
        case "DELETE", ["v1", "mcp", "by-name", name]:
            await engine.settings.mcp.remove(name, by_name=True)
            return {}
        case "DELETE", ["v1", "mcp", server_id]:
            await engine.settings.mcp.remove(server_id)
            return {}
        case "GET", ["v1", "mcp"]:
            return engine.settings.mcp.statuses()
        case "POST", ["v1", "mcp", server_id, action]:
            return await engine.settings.mcp.control(server_id, action)
        case "GET", ["v1", "usage", "daily"]:
            report = engine.daily_usage()
            return {"totals": report.totals, "days": report.by_day}
        case "GET", ["v1", "skills", "packages"]:
            with closing(engine.plugins.host.snapshot()) as catalog:
                return catalog.skills
        case "GET", ["v1", "capabilities"]:
            return engine.capabilities()
        case "GET", ["v1", "startup"]:
            return {"diagnostics": engine.plugins.host.startup_diagnostics}
        case "GET", ["health"]:
            return {"version": 1}
        case "POST", ["v1", "sessions"]:
            meta = SessionMeta(
                **{
                    k: body[k]
                    for k in (
                        "session_id",
                        "namespace",
                        "workspace",
                        "approval_mode",
                        "interaction_mode",
                        "model_route",
                        "reasoning",
                    )
                    if k in body
                }
            )
            ui = SessionUiMeta(title=body.get("title"))
            if "input" in body:
                return await sessions.create_with_input(
                    meta, ui, submission(engine, meta, body["input"], body)
                )
            return sessions.create(meta, ui)
        case "GET", ["v1", "sessions"]:
            return sessions.list(
                SessionListQuery(
                    archived=None
                    if query.get("archived") == "all"
                    else query.get("archived") == "true",
                    session_id=query.get("session_id"),
                    side_of=query.get("side_of"),
                    namespace=query.get("namespace"),
                    limit=int(query.get("limit", "100")),
                    offset=int(query.get("offset", "0")),
                )
            )
        case "GET", ["v1", "sessions", sid]:
            return sessions.get(sid)
        case "PATCH", ["v1", "sessions", sid, "meta"]:
            return sessions.update_meta(sid, cast(SessionMetaPatch, body))
        case "PATCH", ["v1", "sessions", sid, "ui"]:
            return sessions.update_ui(sid, cast(SessionUiMetaPatch, body))
        case "POST", ["v1", "sessions", sid, "fork"]:
            kind = body.get("kind", "branch")
            if kind not in {"branch", "side"}:
                raise ValueError("unknown fork kind")
            session, mapping = sessions.fork(
                SessionFork(sid, body.get("point"), kind, body.get("before_input", False))
            )
            return {
                "session": session,
                "source_session_id": sid,
                "source_message_id": session.lineage.fork_message_id if session.lineage else None,
                "message_id_map": mapping,
            }
        case "GET", ["v1", "sessions", sid, "source-progress"]:
            return sessions.source_progress(sid, int(query["budget"]))
        case "GET", ["v1", "sessions", sid, "messages"]:
            page = sessions.query.list_messages(
                sid,
                message_id=query.get("message_id"),
                before_seq=int(query["before_seq"]) if "before_seq" in query else None,
                limit=int(query.get("limit", "100")),
            )
            if query.get("view") == "conversation":
                return engine.conversation_history(sid, page)
            return page
        case "GET", ["v1", "sessions", sid, "runs", rid]:
            return sessions.query.get_run(sid, rid)
        case "GET", ["v1", "sessions", sid, "inputs"]:
            return sessions.query.list_queued_inputs(sid)
        case "DELETE", ["v1", "sessions", sid, "inputs", iid]:
            return {"cancelled": sessions.cancel_input(sid, iid)}
        case "GET", ["v1", "sessions", sid, "resources"]:
            ids = tuple(query["ids"].split(",")) if "ids" in query else None
            return [ref for ref in sessions.resources.list(sid, ids=ids) if not ref.internal]
        case "POST", ["v1", "sessions", sid, "resources", "release"]:
            await asyncio.to_thread(sessions.release_prepared, sid, tuple(body["retain"]))
            return {}
        case "POST", ["v1", "sessions", sid, "resources", "import"]:

            def acquire():
                path = Path(body["path"])
                if not path.is_file() or path.stat().st_size > 100 * 1024 * 1024:
                    raise ValueError("resource must be a regular file within the 100 MiB limit")
                mime = mimetypes.guess_file_type(path)[0] or "application/octet-stream"
                with path.open("rb") as source:
                    return sessions.resources.put(
                        sid,
                        source,
                        name=path.name,
                        media_type=mime,
                        prepared=body.get("prepared") is True,
                        history_epoch=body.get("history_epoch"),
                    )

            return await asyncio.to_thread(acquire)
        case "GET", ["v1", "sessions", sid, "tree-members"]:
            catalog_scope = query.get("from_catalog") == "true"
            root, members = sessions.tree_scope(sid, from_catalog=catalog_scope)
            return {"session_id": root, "members": members}
        case "POST", ["v1", "sessions", sid, "trash"]:
            return await engine.trash_tree(
                sid, tuple(body["confirmed"]), from_catalog=body.get("from_catalog") is True
            )
        case "POST", ["v1", "sessions", sid, "history", "truncate"]:
            return sessions.truncate(sid, body["before_message_id"], body["expected_last_id"])
        case "POST", ["v1", "sessions", sid, "compact"]:
            run, record = await engine.runs.compact(sid)
            return {
                "run": run,
                "compaction": record,
                "skipped": run.status == "completed" and record is None,
            }
        case "GET", ["v1", "sessions", sid, "context"]:
            return engine.inspect_context(sid)
        case "GET", ["v1", "sessions", sid, "summaries"]:
            return sessions.query.list_compactions(sid)
        case "GET", ["v1", "sessions", sid, "inputs", iid]:
            return sessions.query.input_receipt(sid, iid)
        case "GET", ["v1", "sessions", sid, "runs", rid, "tools"]:
            batch = sessions.query.get_active_tool_batch(sid, rid)
            return (
                {"calls": [_visible_call(c) for c in batch.calls], "outcomes": batch.outcomes}
                if batch
                else None
            )
        case "GET", ["v1", "sessions", sid, "runs", rid, "result"]:
            return engine.run_result(sid, rid)
        case "POST", ["v1", "sessions", sid, "inputs"]:
            item = submission(engine, sid, body["payload"], body)
            return await sessions.enqueue(
                sid, item, edit=HistoryEdit(**body["edit"]) if body.get("edit") else None
            )
        case "POST", ["v1", "sessions", sid, "continue"]:
            run = await engine.continue_session(sid)
            return engine.run_result(sid, run.run_id)
        case "POST", ["v1", "sessions", sid, "runs", rid, "abort"]:
            return await engine.abort(sid, rid, body.get("reason"))
        case "POST", ["v1", "sessions", sid, "interactions", cid, "resolve"]:
            return await engine.answer_call(
                sid,
                body["run_id"],
                body["batch_id"],
                cid,
                body["attempt"],
                body["answer"],
                wait_id=body.get("wait_id"),
            )
        case "POST", ["v1", "sessions", sid, "commands", name]:
            return await engine.plugins.command(sid, name, body.get("argument", ""))
        case "GET", ["v1", "agents", parent, "navigation"]:
            return engine.agents.navigation(parent, query["run"], query["call"], query.get("batch"))
        case "GET", ["v1", "agents", root, "tree"]:
            return engine.agents.tree_snapshot(root)
        case "GET", ["v1", "agents", root, "interactions"]:
            return [
                {
                    "session_id": i.session_id,
                    "run_id": i.run_id,
                    "delegation_id": i.delegation_id,
                    "call": _visible_call(i.call),
                }
                for i in engine.agents.interactions(root)
            ]
        case "GET", ["v1", "agents", root, "handles"]:
            return [
                engine.agents.handle(link)
                for link in engine.agents.relations.list_delegations(root)
                if not query.get("parent") or link.parent_session_id == query["parent"]
            ]
        case "POST", ["v1", "agents", root, "spawn"]:
            with closing(engine.plugins.host.snapshot()) as catalog:
                link = engine.agents.spawn_host(
                    root, body["run_id"], body["request_id"], body["arguments"], catalog.tools
                )
            return engine.agents.handle(link)
        case "GET", ["v1", "delegations", handle]:
            link = engine.agents.relations.get_delegation(handle)
            return engine.agents.read(link)
        case "POST", ["v1", "delegations", handle, "wait"]:
            return engine.agents.handle(await engine.recovery.wait(handle))
        case "POST", ["v1", "delegations", handle, action] if action in {
            "send",
            "interrupt",
            "close",
        }:
            link = engine.agents.relations.get_delegation(handle)
            parent = link.parent_session_id
            if action == "send":
                engine.agents.send(
                    parent,
                    handle,
                    body["message"],
                    steer=body["mode"] == "steer",
                    input_id=body["request_id"],
                )
            elif action == "interrupt":
                await engine.interrupt_agent(parent, handle, body.get("reason"))
                link = engine.agents.relations.get_delegation(handle)
            else:
                link = engine.agents.close(parent, handle)
            return engine.agents.handle(link)
        case "GET", ["v1", "tasks", "counts"]:
            return engine.tasks.store.counts()
        case "GET", ["v1", "tasks"]:
            return engine.tasks.store.list_tasks(
                limit=int(query.get("limit", 100)), offset=int(query.get("offset", 0))
            )
        case "POST", ["v1", "tasks"]:
            return engine.tasks.create(*task_config(body))
        case "GET", ["v1", "tasks", task_id]:
            return engine.tasks.store.get_task(task_id)
        case "PATCH", ["v1", "tasks", task_id]:
            task = engine.tasks.store.get_task(task_id)
            changes: dict[str, Any] = {"revision": body["revision"]}
            if "configuration" in body:
                title, schedule, target = task_config(body["configuration"])
                changes.update(title=title, schedule=schedule, target=target)
            if "enabled" in body:
                changes["enabled"] = body["enabled"]
            return engine.tasks.save(replace(task, **changes))
        case "DELETE", ["v1", "tasks", task_id]:
            engine.tasks.delete(task_id, expected_revision=body["revision"])
            return {}
        case "GET", ["v1", "tasks", task_id, "executions"]:
            return engine.tasks.store.list_executions(task_id)
        case "POST", ["v1", "tasks", task_id, "interrupt"]:
            await engine.tasks.cancel(task_id, expected_execution=body["execution_id"])
            return {}
        case "POST", ["v1", "providers", "check"]:
            return await engine.settings.check_provider(body["route"], body["options"])
        case "GET", ["v1", "settings"]:
            return engine.settings.read()
        case "POST", ["v1", "plugins", "commands", name]:
            return await engine.plugins.command(
                None, name, body.get("argument", ""), workspace=body.get("workspace")
            )
        case "GET", ["v1", "plugins", "commands"]:
            return engine.plugins.commands()
        case "POST", ["v1", "plugins", "collect"]:
            return {"removed": await engine.plugins.host.collect()}
        case "POST", ["v1", "plugins", "publish"]:
            return await engine.plugins.host.publish_source(
                body["source"],
                body.get("owner"),
                body.get("ref"),
                body.get("subdirectory"),
                update=body.get("update", False),
                preview=body.get("preview", False),
            )
        case "POST", ["v1", "plugins", owner, "restart"]:
            await engine.plugins.host.restart(owner)
            return next(p for p in engine.plugins.installed() if p["name"] == owner)
        case "POST", ["v1", "plugins", owner]:
            engine.plugins.install(Path(body["path"]), owner)
            return {"name": owner, "enabled": False}
        case "PUT", ["v1", "plugins", owner]:
            await engine.plugins.host.update(owner, Path(body["path"]))
            return engine.plugins.host.configuration(owner)
        case "DELETE", ["v1", "plugins", owner]:
            await engine.plugins.remove(owner)
            return {"name": owner, "removed": True}
        case "POST", ["v1", "plugins", owner, "preview"]:
            return engine.plugins.host.preview(
                owner, body["values"], body.get("credential_refs", {}), body.get("revision")
            )
        case "GET", ["v1", "plugins", owner, "configuration"]:
            return engine.plugins.host.configuration(owner)
        case "GET", ["v1", "plugins", owner]:
            for installed in engine.plugins.installed():
                if installed["name"] == owner:
                    return installed
            raise MissingRecordError(owner)
        case "PATCH", ["v1", "plugins", owner]:
            changed = await engine.plugins.configure(
                owner,
                enabled=body.get("enabled"),
                config=body.get("config"),
                expected_revision=body.get("revision"),
                credentials=body.get("credential_refs"),
            )
            return next(p for p in engine.plugins.installed() if p["name"] == owner) | {
                "changed": changed
            }
        case "GET", ["v1", "plugins"]:
            return engine.plugins.installed()
        case _:
            raise MissingRecordError("/".join(path))
