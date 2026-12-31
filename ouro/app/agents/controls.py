"""Adapt tool calls to the delegation use cases and resume child waits."""

import json
from collections.abc import Awaitable, Callable, Mapping
from functools import partial
from typing import cast

from ouro.kernel.errors import ToolNotDispatched
from ouro.kernel.host_tools import INTERRUPT_AGENT, SEND_AGENT_MESSAGE, SPAWN_AGENT
from ouro.kernel.ports.storage import message_text
from ouro.kernel.ports.tools import ResolvedToolCall, ToolWait
from ouro.kernel.session import SessionSnapshot
from ouro.kernel.tool import ToolCallRecord, ToolDefinition, ToolOutcomeRecord
from ouro.kernel.values import Json, JsonObject

from .delegation import Agents


class AgentTools:
    def __init__(
        self,
        agents: Agents,
        catalog: Mapping[str, ToolDefinition],
        interrupt: Callable[[str, str, str | None], Awaitable[None]],
    ) -> None:
        self.agents = agents
        self.catalog = catalog
        self.interrupt = interrupt

    def authorize(
        self, session: SessionSnapshot, call: ToolCallRecord, definition: ToolDefinition
    ) -> ResolvedToolCall | None:
        live = self.catalog.get(call.tool_name)
        if live is None or live.binding != definition.binding:
            return None
        return ResolvedToolCall(
            requirement=self.agents.requirement(session, live),
            file_scope=None,
            invoke=partial(self._invoke, session),
        )

    async def _invoke(
        self, session: SessionSnapshot, call: ToolCallRecord, answer: JsonObject | None
    ) -> ToolOutcomeRecord | ToolWait:
        if call.tool_name == SPAWN_AGENT:
            return self._spawn(session, call)

        parent = session.meta.session_id
        if call.tool_name == SEND_AGENT_MESSAGE:
            delegation_id = str(call.arguments["delegation_id"])
            self.agents.send(
                parent,
                delegation_id,
                str(call.arguments["message"]),
                steer=call.arguments.get("mode", "steer") == "steer",
                input_id=f"{call.batch_id}/{call.tool_call_id}",
            )
        elif call.tool_name == INTERRUPT_AGENT:
            delegation_id = str(call.arguments["delegation_id"])
            await self.interrupt(
                parent, delegation_id, cast(str | None, call.arguments.get("reason"))
            )
        else:
            raise ToolNotDispatched(f"unknown agent control: {call.tool_name}")
        data: JsonObject = {"delegation_id": delegation_id}
        return ToolOutcomeRecord(
            *call.key, {"structured": data, "content": json.dumps(data, ensure_ascii=False)}
        )

    def _spawn(
        self, session: SessionSnapshot, call: ToolCallRecord
    ) -> ToolOutcomeRecord | ToolWait:
        parent = session.meta.session_id
        delegation = (call.interaction or {}).get("delegation_id")
        link = (
            self.agents.owned(parent, delegation)
            if isinstance(delegation, str)
            else self.agents.spawn(session, call, self.catalog)
        )
        if link.execution_mode == "sync" and link.status in {"running", "requested"}:
            return ToolWait("waiting_child", {"delegation_id": link.delegation_id})
        handle: JsonObject = {
            "delegation_id": link.delegation_id,
            "agent_id": link.definition["agent_id"],
            "agent_name": link.definition["name"],
            "session_id": link.child_session_id,
            "status": "aborted" if link.status == "cancelled" else link.status,
        }
        structured: JsonObject = {"handle": handle}
        content = handle.copy()
        refs: Json = []
        if link.execution_mode == "sync" and link.result and link.child_session_id:
            terminal = link.result
            refs = terminal["resource_refs"]
            content["result"] = message_text(
                self.agents.query,
                link.child_session_id,
                cast(str | None, terminal["result_message_id"]),
            )
            if terminal["error"]:
                content["error"] = terminal["error"]
            structured["result"] = {
                "terminal_status": handle["status"],
                **{key: terminal[key] for key in ("result_message_id", "usage", "error")},
            }
        result: JsonObject = {
            "content": json.dumps(content, ensure_ascii=False),
            "structured": structured,
            "resource_refs": refs,
        }
        return ToolOutcomeRecord(
            *call.key,
            result,
            link.status in {"failed", "cancelled"},
        )
