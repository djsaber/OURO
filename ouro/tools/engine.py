"""Dispatch kernel calls to native and MCP tools registered in the host catalog."""

from collections.abc import Callable
from copy import deepcopy
from dataclasses import replace
from functools import partial

from ouro.kernel.errors import ToolNotDispatched, ToolResultContractError
from ouro.kernel.permissions import AuthorizationRequirement
from ouro.kernel.ports.tools import ResolvedToolCall, ToolWait
from ouro.kernel.session import SessionSnapshot
from ouro.kernel.tool import (
    FileScope,
    ToolCallRecord,
    ToolDefinition,
    ToolOutcomeRecord,
    decode_file_scope,
    valid_file_scope,
)
from ouro.kernel.values import JsonObject
from ouro.serialization.interactions import (
    AnswerResolution,
    ToolInputResolution,
    UnattendedResolution,
)
from ouro.tools.base import (
    Tool,
    ToolExecutionAborted,
    ToolExecutionContext,
    ToolExecutionInterrupted,
    ToolInputRequest,
    ToolInvocation,
    ToolResult,
)
from ouro.tools.registry import ToolRegistry
from ouro.tools.result_content import limit_result_content
from ouro.tools.schema import tool_argument_error


async def _invoke_tool(
    tool: Tool,
    invocation: ToolInvocation,
    context: ToolExecutionContext | None = None,
    *,
    resolution: ToolInputResolution | None = None,
    request: ToolInputRequest | None = None,
    validate_arguments: bool = True,
) -> ToolResult | ToolInputRequest:
    context = context or ToolExecutionContext()
    context.raise_if_aborted()
    try:
        if validate_arguments and (
            error := tool_argument_error(tool.definition, invocation.arguments)
        ):
            raise ToolNotDispatched(error)

        if resolution is None:
            result = await tool.execute(invocation, context=context)
        else:
            assert request is not None
            result = await tool.resume(invocation, resolution, request=request, context=context)
        if not isinstance(result, ToolInputRequest) and (
            not isinstance(result, ToolResult)
            or (result.tool_name, result.tool_call_id)
            != (invocation.tool_name, invocation.tool_call_id)
        ):
            raise ToolResultContractError("Tool returned an invalid result for this call")
    except ToolExecutionAborted as exc:
        raise ToolExecutionInterrupted(str(exc)) from None
    if isinstance(result, ToolResult):
        content, truncated = limit_result_content(
            result.content,
            text_limit=context.max_output_chars,
            media_limit=context.max_output_media_chars,
        )
        if truncated:
            result = result.model_copy(
                update={
                    "content": content,
                    "metadata": result.metadata | {"output_truncated": True},
                }
            )
    return result


async def invoke_native(
    registry: ToolRegistry,
    invocation: ToolInvocation,
    context: ToolExecutionContext | None = None,
    *,
    resolution: ToolInputResolution | None = None,
    request: ToolInputRequest | None = None,
    validate_arguments: bool = True,
) -> ToolResult | ToolInputRequest:
    tool = registry.get(invocation.tool_name)
    return await _invoke_tool(
        tool,
        invocation,
        context,
        resolution=resolution,
        request=request,
        validate_arguments=validate_arguments,
    )


class EngineTools:
    def __init__(
        self,
        registry: ToolRegistry,
        requirement: Callable[[SessionSnapshot, ToolDefinition], AuthorizationRequirement],
        context: Callable[[SessionSnapshot], ToolExecutionContext] = lambda s: ToolExecutionContext(
            workspace=s.meta.workspace
        ),
        *,
        validate_arguments: bool = True,
    ) -> None:
        self.registry = registry
        self.live_requirement = requirement
        self.context = context
        self.validate_arguments = validate_arguments

    def revision(self) -> int:
        return self.registry.revision

    def definitions(self) -> dict[str, ToolDefinition]:
        return {d.name: d for d in self.registry.definitions()}

    @staticmethod
    def _describe_file_scope(tool: Tool, arguments: JsonObject) -> FileScope | None:
        if tool.describe_file_scope is None or tool.definition.source == "mcp":
            return None
        try:
            trusted = tool.definition.source == "builtin" and tool.definition.owner_id is None
            scope = tool.describe_file_scope(arguments if trusted else deepcopy(arguments))
        except Exception:
            return None
        if not isinstance(scope, FileScope):
            return None
        return valid_file_scope(scope.additive, scope.paths)

    def authorize(
        self, session: SessionSnapshot, call: ToolCallRecord, definition: ToolDefinition
    ) -> ResolvedToolCall | None:
        try:
            tool = self.registry.get(call.tool_name)
        except KeyError:
            return None
        live = tool.definition
        if live.binding != definition.binding:
            return None
        requirement = self.live_requirement(session, live)
        file_scope = self._describe_file_scope(tool, call.arguments)
        return ResolvedToolCall(
            requirement=requirement,
            file_scope=file_scope,
            invoke=partial(self._invoke, session, tool),
        )

    async def _invoke(
        self,
        session: SessionSnapshot,
        tool: Tool,
        call: ToolCallRecord,
        answer: JsonObject | None,
    ) -> ToolOutcomeRecord | ToolWait:
        d = tool.definition
        invocation = ToolInvocation(
            session_id=session.meta.session_id,
            run_id=session.state.active_run_id or "",
            tool_call_id=call.tool_call_id,
            tool_name=d.name,
            arguments=call.arguments,
        )
        request = None
        resolution = None
        if answer is not None:
            request = ToolInputRequest.model_validate((call.interaction or {}).get("request"))
            resolution = (
                UnattendedResolution.model_validate(answer)
                if answer.get("kind") == "unattended"
                else AnswerResolution.model_validate(answer)
            )
        context = self.context(session)
        if tool.describe_file_scope is not None:
            valid, scope = decode_file_scope(call.host.get("approval_file_scope"))
            if not valid or (scope is not None and scope.resolved_paths is None):
                raise ToolNotDispatched("Cannot verify file targets")
            context = replace(context, file_scope=scope)
        result = await _invoke_tool(
            tool,
            invocation,
            context,
            resolution=resolution,
            request=request,
            validate_arguments=self.validate_arguments,
        )
        if isinstance(result, ToolInputRequest):
            return ToolWait(
                "waiting_user",
                {"request": result.model_dump(mode="json")},
                unattended_reply=tool.unattended_reply,
            )
        return call.outcome(result.model_dump(mode="json", exclude_none=True), result.is_error)
