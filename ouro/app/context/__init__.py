import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from time import monotonic
from typing import Any, cast

from ouro.app.extensions import HookRunner
from ouro.app.sessions.attachments import project_uploads
from ouro.kernel.context import (
    BUILTIN_SUMMARY_STRATEGY,
    CompactionRecord,
    ModelRequestHeader,
    PreparedRequest,
    compose_system_prompt,
)
from ouro.kernel.errors import ConfigError, ContextBlockedError
from ouro.kernel.host_tools import RUN_CODE_TOOL_NAME
from ouro.kernel.message import MessageMeta, MessageRecord, context_frames
from ouro.kernel.ports.extensions import CapabilitySnapshot, SkillPackage
from ouro.kernel.ports.provider import ModelProvider
from ouro.kernel.ports.storage import ContextQueryPort, SessionLedgerPort
from ouro.kernel.program import program_checkpoint
from ouro.kernel.session import ModeMutation, SessionSnapshot
from ouro.kernel.skill import render_agent_skills_prompt
from ouro.kernel.submission import Submission
from ouro.kernel.tool import ToolDefinition
from ouro.kernel.values import JsonObject, new_id

from .history import RunHistory, compaction_message
from .inspection import inspect_request, projection_options, record_input
from .media import MediaProjection
from .programmatic import ProgramDirectory
from .summary import CompactionSettings, summarize


@dataclass(frozen=True, slots=True)
class PreparedTurn:
    """Keep the resolved target with the request built for it until dispatch."""

    request: PreparedRequest
    provider: ModelProvider
    offered: dict[str, ToolDefinition]

    def native_call_hint(self, name: str) -> str | None:
        if name not in self.offered:
            return None
        return (
            f"Call this tool only inside {RUN_CODE_TOOL_NAME}. "
            f"Use call({json.dumps(name)}, arguments) with the original argument dict."
        )

    def submission_checkpoint(self, plan: Submission) -> JsonObject:
        if self.offered and len(plan.calls) == 1 and plan.calls[0].tool_name == RUN_CODE_TOOL_NAME:
            activations = cast(list[str], self.request.header.context["mode_activations"])
            return program_checkpoint(plan, self.offered, tuple(activations))
        return plan.checkpoint()


class ContextBuilder:
    def __init__(
        self,
        ledger: SessionLedgerPort,
        query: ContextQueryPort,
        agent_prompt: str | Callable[[SessionSnapshot], str],
        media: MediaProjection,
        needs_compaction: Callable[[PreparedRequest], bool] | None = None,
        compaction: Callable[[], CompactionSettings] = CompactionSettings,
        available: Callable[
            [SessionSnapshot, Mapping[str, ToolDefinition]], Iterable[ToolDefinition]
        ] = lambda session, tools: tools.values(),
        workspace_skills: Callable[
            [str | None, tuple[SkillPackage, ...]], tuple[SkillPackage, ...]
        ] = lambda workspace, declared: declared,
    ) -> None:
        self.ledger = ledger
        self.query = query
        self.agent_prompt = agent_prompt
        self.media = media
        self.available = available
        self.workspace_skills = workspace_skills
        self.needs_compaction = needs_compaction
        self.compaction = compaction

    def inspect(self, session_id: str, *, content: bool) -> dict[str, Any]:
        value = inspect_request(self.query, self.media.resources, session_id, content=content)
        status = value["context_status"]
        if content and status and (mid := status.get("response_message_id")):
            page = self.query.list_messages(session_id, message_id=mid, limit=1)
            if page.messages:
                value["response"] = page.messages[0]
        return value

    async def prepare(
        self,
        session: SessionSnapshot,
        snapshot: CapabilitySnapshot,
        *,
        prompt: str = "",
        tools: tuple[str, ...] | None = None,
        compact: bool = False,
        history: RunHistory | None = None,
        ptc: ProgramDirectory | None = None,
    ) -> PreparedTurn:
        session_id = session.meta.session_id
        previous = session.state.active_compaction_id
        history = history or RunHistory()
        history.load(self.query, session)
        messages, frames = history.messages, history.frames
        try:
            instructions = (
                self.agent_prompt(session) if callable(self.agent_prompt) else self.agent_prompt
            )
        except ConfigError as exc:
            raise ContextBlockedError(f"Cannot prepare system instructions: {exc}") from exc
        skills = self.workspace_skills(session.meta.workspace, snapshot.skills)
        prefix = compose_system_prompt(instructions, render_agent_skills_prompt(skills))
        projected = []
        deliveries: dict[str, ModeMutation] = {}
        async for hook, decision in HookRunner().decisions(
            snapshot, "before_model_request", session, {"system_prompt": prefix}
        ):
            addition = decision.get("prefix")
            if isinstance(addition, str) and addition:
                prefix = compose_system_prompt(prefix, addition)
            text = decision.get("context")
            if isinstance(text, str) and hook.when_mode and not compact:
                mode = next(m for m in session.modes.modes if m.mode_id == hook.when_mode)
                if mode.context_delivered:
                    continue
                message = MessageRecord(
                    "harness",
                    text,
                    meta=MessageMeta(
                        owner_id=hook.owner_id,
                        semantic_tag=cast(str | None, decision.get("semantic_tag")),
                    ),
                )
                projected.append(message)
                deliveries[mode.mode_id] = ModeMutation(
                    mode.mode_id,
                    mode.version,
                    replace(mode, context_delivered=True),
                    after_message_id=message.message_id,
                )
        if projected and session.state.active_run_id:
            run = self.query.get_run(session_id, session.state.active_run_id)
            self.ledger.commit_turn_step(
                session_id, run, messages=tuple(projected), mode_updates=tuple(deliveries.values())
            )
            messages += tuple(projected)
        route = session.meta.model_route or "default"
        provider = snapshot.get_provider(route)(
            {
                "model_route": route,
                "workspace": session.meta.workspace,
                "reasoning": session.meta.reasoning,
            }
        )
        boundary = session.state.media_elided_through_seq
        # Closed, unprojected frames cannot contain uploads or media. Keep their
        # contents and sizes together while rebuilding the variable suffix.
        offset = len(history.prefix.sizes)
        count = history.prefix.message_count
        pending = messages[count:]
        if any(m.meta.upload_blocks for m in pending):
            pending = tuple(project_uploads(self.media.resources, session_id, m) for m in pending)
            messages = messages[:count] + pending
        structured = any(isinstance(m.content, list) for m in pending)
        if structured or messages is not history.messages:
            tail = frames[offset:] if messages is history.messages else context_frames(pending)
            if structured:
                tail, boundary = self.media.prepare(
                    session_id, provider.input_modalities, tail, boundary
                )
            frames = frames[:offset] + tail

        header = ModelRequestHeader(
            new_id("ctx"),
            route,
            {
                "session_id": session_id,
                "epoch": session.state.history_epoch,
                "run_id": session.state.active_run_id,
                "previous_id": previous,
                **projection_options(provider),
                "mode_activations": [m.activation_id for m in session.modes.modes],
                "media_elided_through_seq": boundary,
            },
            usage_bindings=tuple(m.usage_binding for m in session.modes.modes if m.usage_binding),
        )
        visible = tuple(
            tool
            for tool in self.available(session, snapshot.tools)
            if tools is None or tool.name in tools
        )
        offered: dict[str, ToolDefinition] = {}
        base_prefix = prefix
        if ptc is not None and not compact:
            visible, prefix, offered = ptc.split(visible, prefix)
        prepared = PreparedRequest(
            header, prefix, frames, visible, restrict_tools=tools is not None
        )
        settings = self.compaction()
        budget = provider.context_budget
        prepared, fixed, sizes = record_input(prepared, messages, budget, run_history=history)
        if offered and budget and fixed > budget.input_tokens:
            raise ContextBlockedError("PTC directory exceeds the fixed model input budget")
        total = fixed + sum(sizes)
        automatic = (
            budget
            and settings.policy.auto_enabled
            and (total >= int(budget.input_tokens * settings.policy.trigger_ratio))
        )
        if compact or automatic or self.needs_compaction and self.needs_compaction(prepared):
            end = len(frames) - 1
            # A leading summary may share its frame with a later tool exchange.
            minimum = 2 if previous and len(frames[0].messages) == 1 else 1
            if budget and end > minimum:
                target = int(budget.input_tokens * settings.policy.target_ratio) - fixed
                retained = sizes[-1]
                while end > minimum and retained + sizes[end - 1] <= target:
                    end -= 1
                    retained += sizes[end]
            if end >= minimum:
                eligible = frames[:end]
                # Inspection must compare projections against their source blocks.
                prefix_messages = messages[: sum(len(f.messages) for f in eligible)]
                through = prefix_messages[-1]
                summary_input = replace(prepared, frames=eligible)
                if offered:
                    summary_input = replace(summary_input, system_prompt=base_prefix, tools=())
                started = monotonic()
                tokens_before = total
                failures = []
                for strategy in (settings.strategy, settings.fallback):
                    if strategy is None:
                        continue
                    try:
                        if strategy == BUILTIN_SUMMARY_STRATEGY:
                            if session.state.active_run_id is None:
                                raise ContextBlockedError(
                                    "summary generation requires an active run"
                                )
                            draft = await summarize(
                                snapshot,
                                summary_input,
                                session.meta,
                                self.query.get_run(session_id, session.state.active_run_id),
                                self.ledger,
                                prefix_messages,
                                settings,
                                self.media,
                            )
                        else:
                            prefix_request, _, _ = record_input(
                                summary_input, prefix_messages, budget
                            )
                            draft = await snapshot.get_compaction(strategy)(prefix_request)
                        if not draft.summary.strip():
                            raise ValueError("compaction returned an empty summary")
                        break
                    except (ValueError, KeyError) as exc:
                        failures.append(f"{strategy}: {exc}")
                else:
                    raise ContextBlockedError("; ".join(failures))
                record = CompactionRecord(
                    session_id,
                    session.state.history_epoch,
                    through.message_id,
                    draft.summary,
                    previous_id=previous,
                    media_elided_through_seq=boundary,
                    trigger="manual" if compact else "auto",
                    model_route=draft.model_route or header.model_route,
                    strategy_id=strategy,
                    covered_message_count=through.seq,
                )
                summary = context_frames((compaction_message(record.summary),))
                prepared = replace(
                    prepared,
                    frames=summary + frames[end:],
                    header=replace(
                        header, context=header.context | {"previous_id": record.compaction_id}
                    ),
                )
                prepared, fixed, sizes = record_input(prepared, messages, budget)
                total = fixed + sum(sizes)
                if budget and total > budget.input_tokens:
                    raise ContextBlockedError("Compacted context exceeds the model input budget")
                self.ledger.commit_compaction(
                    session_id,
                    replace(
                        record,
                        estimated_tokens_before=tokens_before,
                        metrics_after=cast(JsonObject, prepared.header.context["metrics"]),
                        duration_seconds=monotonic() - started,
                    ),
                )
                # The summary replaced the prefix from this attempt.
                history = None
        if prompt:
            prepared = replace(prepared, system_prompt=compose_system_prompt(prefix, prompt))
            prepared, fixed, sizes = record_input(prepared, messages, budget, run_history=history)
            total = fixed + sum(sizes)
        if budget and total > budget.input_tokens:
            raise ContextBlockedError("Context exceeds the model input budget")
        return PreparedTurn(prepared, provider, offered)
