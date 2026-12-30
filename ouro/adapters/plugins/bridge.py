"""Bridge adapters translating between OURO kernel ports and the plugin SDK."""

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AsyncExitStack, closing
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Protocol

from ouro.kernel.context import CompactionRecord, PreparedRequest
from ouro.kernel.dialogue import project_provider_messages
from ouro.kernel.driver import (
    DriverFinished,
    DriverResume,
    DriverSuspended,
    RunDriverContext,
)
from ouro.kernel.permissions import (
    AuthorizationRequirement,
    ReviewCall,
    ReviewContext,
    ReviewDecision,
)
from ouro.kernel.ports.extensions import ApprovalReviewer, CompactionStrategy, SkillPackage
from ouro.kernel.ports.provider import (
    ModelProviderFactory,
    ProviderCompletion,
    ProviderRetryNotice,
    ProviderStreamEvent,
    ProviderUsage,
    ToolCallDelta,
)
from ouro.kernel.ports.tools import ToolRuntimePort
from ouro.kernel.provider_input import (
    ProviderContinuationArtifact,
    message_fields,
    model_message,
    provider_tool,
)
from ouro.kernel.session import SessionSnapshot
from ouro.kernel.tool import FileScope, ToolCallRecord, ToolDefinition
from ouro.kernel.values import Json, JsonObject, new_id
from ouro.sdk import plugins as sdk


def request_view(request: PreparedRequest) -> sdk.ModelRequest:
    prompt, messages = project_provider_messages(
        (model_message(m) for frame in request.frames for m in frame.messages),
        system_prompt=request.system_prompt,
    )
    return sdk.ModelRequest(
        request.header.request_id,
        request.header.model_route,
        prompt,
        tuple(map(message_fields, messages)),
        tuple(deepcopy(provider_tool(t)) for t in request.tools),
    )


class Provider:
    def __init__(self, stream: sdk.Provider, options: JsonObject) -> None:
        self.options = options
        self.handler = stream

    async def stream(self, request: PreparedRequest) -> AsyncIterator[ProviderStreamEvent]:
        view = request_view(request)
        options = deepcopy(self.options)
        events = self.handler(
            replace(view, model=str(options.get("model") or view.model), options=options)
        )
        origin: dict[str, Any] = {
            "model": options.get("model") or view.model,
            "provider": options.get("provider_id") or view.model,
            "endpoint": options.get("endpoint_id"),
        }
        try:
            async for item in events:
                yield ProviderStreamEvent(
                    item.kind,
                    text=item.text if item.kind == "text_delta" else None,
                    reasoning_content=item.text if item.kind == "reasoning_delta" else None,
                    error=item.text if item.kind == "error" else None,
                    error_code=item.error_code,
                    completion=ProviderCompletion(**{**origin, **(item.completion or {})})
                    if item.kind == "done"
                    else None,
                    usage=ProviderUsage(**item.usage) if item.usage else None,
                    tool_call_delta=ToolCallDelta(**item.tool_call_delta)
                    if item.tool_call_delta
                    else None,
                    continuation=ProviderContinuationArtifact(**item.continuation)
                    if item.continuation
                    else None,
                    retry=ProviderRetryNotice(**item.retry) if item.retry else None,
                )
        finally:
            if close := getattr(events, "aclose", None):
                await close()


class DriverAPI:
    def __init__(self, context: RunDriverContext) -> None:
        self._context: RunDriverContext | None = context

    @property
    def context(self) -> RunDriverContext:
        if self._context is None:
            raise RuntimeError("The driver invocation has ended")
        return self._context

    def close(self) -> None:
        self._context = None

    async def request_model(
        self, *, prompt: str = "", tools: tuple[str, ...] | None = None
    ) -> sdk.Response:
        reply = await self.context.request_model(prompt=prompt, tools=tools)
        return sdk.Response(reply.response_id, reply.text, bool(reply.tool_calls))

    async def execute_model_tools(self, response_id: str, *, checkpoint: Json) -> sdk.Batch:
        result = await self.context.execute_model_tools(response_id, checkpoint=checkpoint)
        return sdk.Batch(result.suspended, tuple(asdict(r) for r in result.results))

    async def execute_tools(self, calls: tuple[sdk.Call, ...], *, checkpoint: Json) -> sdk.Batch:
        batch_id = new_id()
        batch = tuple(
            ToolCallRecord(batch_id, c.call_id, i, c.name, c.arguments) for i, c in enumerate(calls)
        )
        result = await self.context.execute_tools(batch, checkpoint=checkpoint)
        return sdk.Batch(result.suspended, tuple(asdict(r) for r in result.results))


async def drive(
    driver: sdk.Driver, context: RunDriverContext, resume: DriverResume | None
) -> DriverFinished | DriverSuspended:
    state = (
        sdk.Resume(resume.checkpoint, tuple(asdict(r) for r in resume.results)) if resume else None
    )
    with closing(DriverAPI(context)) as api:
        result = await driver(api, state)
    return (
        DriverFinished(result.text, result.response_id)
        if isinstance(result, sdk.Finished)
        else DriverSuspended()
    )


async def compact(handler: sdk.CompactionStrategy, request: PreparedRequest) -> CompactionRecord:
    header = request.header
    epoch = header.context["epoch"]
    assert isinstance(epoch, int)
    return CompactionRecord(
        str(header.context["session_id"]),
        epoch,
        request.frames[-1].messages[-1].message_id,
        await handler(request_view(request)),
    )


class MCPTools(ToolRuntimePort, Protocol):
    def definitions(self) -> Mapping[str, ToolDefinition]: ...
    def revision(self) -> int: ...


class MCPConnection(Protocol):
    def __call__(
        self, owner: str, servers: tuple[sdk.MCP, ...], stack: AsyncExitStack
    ) -> Awaitable[MCPTools]: ...


@dataclass(frozen=True, slots=True)
class NativeTools:
    definitions: Callable[[], dict[str, ToolDefinition]]
    runtimes: Callable[[Mapping[str, ToolDefinition]], Mapping[str, ToolRuntimePort]]
    revision: Callable[[], object] = lambda: 0
    approval_reviewers: Mapping[str, ApprovalReviewer] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class NativeModels:
    routes: Mapping[str, ModelProviderFactory]
    resolve: Callable[[str, Mapping[str, ModelProviderFactory]], ModelProviderFactory]


def _sdk_file_scope(scope: FileScope | None) -> sdk.FileScope | None:
    return (
        sdk.FileScope(scope.additive, scope.paths, scope.base_dir, scope.resolved_paths)
        if scope is not None
        else None
    )


def _sdk_review_call(call: ReviewCall) -> sdk.ReviewCall:
    return sdk.ReviewCall(
        tool_call_id=call.tool_call_id,
        tool_name=call.tool_name,
        identity=call.identity,
        source=call.source,
        effect=call.effect,
        batch_index=call.batch_index,
        file_scope=_sdk_file_scope(call.file_scope),
        arguments=deepcopy(call.arguments),
        metadata=deepcopy(call.metadata),
    )


class PluginApprovalReviewer:
    def __init__(self, reviewer: sdk.ApprovalReviewer) -> None:
        self._reviewer = reviewer
        self.needs_context = bool(getattr(reviewer, "needs_context", True))

    async def review(self, context: ReviewContext) -> ReviewDecision:
        view = sdk.ReviewContext(
            call=_sdk_review_call(context.call),
            session_id=context.session_id,
            session_kind=context.session_kind,
            workspace=context.workspace,
            approval_mode=context.approval_mode,
            unattended=context.unattended,
            active_modes=context.active_modes,
            batch=tuple(_sdk_review_call(item) for item in context.batch),
            batch_truncated=context.batch_truncated,
            recent_inputs=tuple(
                sdk.ReviewInput(item.source, item.text) for item in context.recent_inputs
            ),
            recent_steps=tuple(
                sdk.ReviewStep(item.tool_name, item.effect, item.is_error, item.summary)
                for item in context.recent_steps
            ),
        )
        result = await self._reviewer.review(view)
        if not isinstance(result, sdk.ReviewDecision):
            raise TypeError("approval reviewer must return a ReviewDecision")
        return ReviewDecision(result.decision, result.reason)


@dataclass(frozen=True, slots=True)
class NativeCatalog:
    tools: NativeTools
    providers: NativeModels
    skills: tuple[SkillPackage, ...]
    compactions: Mapping[str, CompactionStrategy]
    tokens: Callable[[str, str], int | None]
    requirement: Callable[[SessionSnapshot, ToolDefinition], AuthorizationRequirement]
    mcp: MCPConnection
    instructions: Callable[[str | None], str]
