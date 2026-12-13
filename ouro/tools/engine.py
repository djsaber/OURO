"""Dispatch kernel calls to native and MCP tools registered in the host catalog."""

from collections.abc import Callable

from ouro.kernel.cancellation import CallbackCancelled
from ouro.kernel.errors import UnknownToolOutcome
from ouro.kernel.permissions import PermissionMode
from ouro.kernel.ports.tools import ToolWait
from ouro.kernel.session import SessionSnapshot
from ouro.kernel.tool import ToolCallRecord, ToolDefinition, ToolOutcomeRecord
from ouro.kernel.values import JsonObject
from ouro.serialization.interactions import (
    AnswerResolution,
    ToolInputResolution,
    UnattendedResolution,
)
from ouro.tools.base import (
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


async def invoke_native(
    registry: ToolRegistry,
    invocation: ToolInvocation,
    context: ToolExecutionContext | None = None,
    *,
    resolution: ToolInputResolution | None = None,
    request: ToolInputRequest | None = None,
) -> ToolResult | ToolInputRequest:
    context = context or ToolExecutionContext()
    context.raise_if_aborted()
    tool = registry.get(invocation.tool_name)
    try:
        if error := tool_argument_error(tool.definition, invocation.arguments):
            return ToolResult(
                tool_call_id=invocation.tool_call_id,
                tool_name=invocation.tool_name,
                is_error=True,
                content=error,
                structured={"error_type": "ToolArgumentValidationError"},
            )

        async def dispatch() -> ToolResult | ToolInputRequest:
            if resolution is None:
                return await tool.execute(invocation, context=context)
            assert request is not None
            return await tool.resume(invocation, resolution, request=request, context=context)

        result = await context.invoke_owned(dispatch) if context.signal else await dispatch()
        if not isinstance(result, ToolInputRequest) and (
            not isinstance(result, ToolResult)
            or (result.tool_name, result.tool_call_id)
            != (invocation.tool_name, invocation.tool_call_id)
        ):
            return ToolResult(
                tool_call_id=invocation.tool_call_id,
                tool_name=invocation.tool_name,
                is_error=True,
                content="Tool returned an invalid result for this call",
                structured={"error_type": "ToolResultContractError"},
            )
    except (CallbackCancelled, ToolExecutionAborted) as exc:
        raise ToolExecutionInterrupted(str(exc)) from None
    except UnknownToolOutcome:
        raise
    except Exception as exc:
        action = "resume failed" if resolution is not None else "failed"
        return ToolResult(
            tool_call_id=invocation.tool_call_id,
            tool_name=invocation.tool_name,
            content=f"Tool {invocation.tool_name} {action}: [{type(exc).__name__}] {exc}",
            structured={"error_type": type(exc).__name__},
            is_error=True,
        )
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


class EngineTools:
    def __init__(
        self,
        registry: ToolRegistry,
        permission: Callable[[SessionSnapshot, ToolDefinition], PermissionMode],
        context: Callable[[SessionSnapshot], ToolExecutionContext] = lambda s: ToolExecutionContext(
            workspace=s.meta.workspace
        ),
    ) -> None:
        self.registry = registry
        self.live_permission = permission
        self.context = context

    def definitions(self) -> dict[str, ToolDefinition]:
        return {d.name: d for d in self.registry.definitions()}

    def permission(
        self, session: SessionSnapshot, call: ToolCallRecord, definition: ToolDefinition
    ) -> PermissionMode:
        try:
            d = self.registry.get(call.tool_name).definition
        except KeyError:
            return "deny"
        if d.binding != definition.binding:
            return "deny"
        return self.live_permission(session, d)

    async def invoke(
        self, session: SessionSnapshot, call: ToolCallRecord, *, answer: JsonObject | None
    ) -> ToolOutcomeRecord | ToolWait:
        tool = self.registry.get(call.tool_name)
        d = tool.definition

        def outcome(result: JsonObject, error: bool = False) -> ToolOutcomeRecord:
            return ToolOutcomeRecord(call.batch_id, call.tool_call_id, call.attempt, result, error)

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
        result = await invoke_native(
            self.registry, invocation, self.context(session), resolution=resolution, request=request
        )
        if isinstance(result, ToolInputRequest):
            return ToolWait("waiting_user", {"request": result.model_dump(mode="json")})
        return outcome(result.model_dump(mode="json", exclude_none=True), result.is_error)
