"""Built-in rule-based approval reviewer and bounded review-context builder."""

import json
import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from ouro.kernel.permissions import (
    ReviewCall,
    ReviewContext,
    ReviewDecision,
    ReviewInput,
    ReviewStep,
)
from ouro.kernel.ports.extensions import CapabilitySnapshot
from ouro.kernel.ports.storage import SessionQueryPort
from ouro.kernel.redaction import redact_text
from ouro.kernel.session import SessionSnapshot
from ouro.kernel.tool import FileScope, ToolCallRecord, ToolDefinition, ToolEffect
from ouro.kernel.values import JsonObject

BUILTIN_RULES_REVIEWER_ID = "builtin.rules"
CURRENT_CALL_MAX_BYTES = 32 * 1024
BATCH_MAX_BYTES = 64 * 1024
RECENT_INPUTS_MAX_BYTES = 4 * 1024
RECENT_STEPS_MAX_COUNT = 12
RECENT_STEPS_MAX_BYTES = 8 * 1024

_SENSITIVE_NAMES = frozenset(
    {".git", ".ssh", ".aws", ".gnupg", ".kube", ".envrc", ".npmrc", ".pypirc", ".netrc"}
)
_REVIEW_INPUT_SOURCES = frozenset({"user", "task", "delegation", "plugin", "host"})
_JSON_ENCODER = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"))


def _is_sensitive_path(path: Path) -> bool:
    for part in path.parts:
        lowered = part.casefold()
        if os.name == "nt":
            lowered = lowered.rstrip(" .")
        if lowered in _SENSITIVE_NAMES:
            return True
        if lowered == ".env" or lowered.startswith(".env."):
            return True
        if lowered.endswith((".pem", ".key")):
            return True
    return False


class RuleApprovalReviewer:
    """Deterministic approval reviewer for workspace-bounded additive writes.

    Does not read file contents, probe target existence, copy large arguments, or query
    session history. Missing files are fine. Other resolution errors require confirmation.
    """

    needs_context: bool = False

    async def review(self, context: ReviewContext) -> ReviewDecision:
        if context.call.effect != "state_changing":
            return ReviewDecision("ask", "Tool effect is unknown and requires confirmation.")
        scope = context.call.file_scope
        if scope is None or not scope.additive or not scope.paths:
            return ReviewDecision(
                "ask", "Tool call is not a verifiable additive workspace file operation."
            )
        if not context.workspace or not context.workspace.strip():
            return ReviewDecision("ask", "Session has no workspace boundary.")
        if not scope.base_dir or scope.resolved_paths is None:
            return ReviewDecision("ask", "Target file path could not be resolved.")
        workspace_root = Path(scope.base_dir)
        for raw, resolved in zip(scope.paths, scope.resolved_paths, strict=True):
            if not raw:
                return ReviewDecision("ask", "Tool call file scope contains an invalid path.")
            target = Path(resolved)
            if not target.is_relative_to(workspace_root):
                return ReviewDecision("ask", "Target lies outside the session workspace.")
            if _is_sensitive_path(Path(raw)) or _is_sensitive_path(target):
                return ReviewDecision("ask", "Target matches a sensitive file pattern.")
        return ReviewDecision("allow", "Verified workspace-bounded additive file operation.")


def _serialized_bytes(value: object, *, limit: int | None = None) -> int:
    """Measure compact UTF-8 JSON bytes, aborting early once ``limit`` is exceeded."""
    try:
        if limit is None:
            return len(_JSON_ENCODER.encode(value).encode("utf-8"))
        total = 0
        for chunk in _JSON_ENCODER.iterencode(value):
            total += len(chunk.encode("utf-8"))
            if total > limit:
                return limit + 1
        return total
    except TypeError, ValueError:
        return (limit if limit is not None else CURRENT_CALL_MAX_BYTES) + 1


def _definition_metadata(definition: ToolDefinition) -> JsonObject:
    raw = getattr(definition, "metadata", None)
    return raw if isinstance(raw, dict) else {}


def _header_bytes(call: ReviewCall) -> int:
    total = (
        len(call.tool_call_id.encode("utf-8"))
        + len(call.tool_name.encode("utf-8"))
        + len(call.identity.encode("utf-8"))
        + len(call.source.encode("utf-8"))
        + len(call.effect.encode("utf-8"))
    )
    if call.file_scope is not None:
        scope = call.file_scope
        total += 8 + len(scope.base_dir.encode("utf-8"))
        total += sum(len(path.encode("utf-8")) for path in scope.paths)
        total += sum(len(path.encode("utf-8")) for path in scope.resolved_paths or ())
    return total


def _payload_bytes(arguments: JsonObject, metadata: JsonObject, *, limit: int) -> int:
    if limit < 0:
        return limit + 1
    arg_bytes = _serialized_bytes(arguments, limit=limit) if arguments else 2
    if arg_bytes > limit:
        return limit + 1
    meta_bytes = _serialized_bytes(metadata, limit=limit - arg_bytes) if metadata else 2
    return arg_bytes + meta_bytes


@dataclass(slots=True)
class _CachedSibling:
    header: ReviewCall
    header_bytes: int
    arguments: JsonObject
    metadata: JsonObject
    full: ReviewCall | None = None
    payload_bytes: int | None = None
    measured_limit: int = -1


class ReviewBatchCache:
    """Batch-scoped cache shared by semantic review calls within one tool batch.

    Caches recent history and original sibling byte sizes for the lifetime of one batch;
    discarded automatically when the batch finishes.
    """

    def __init__(
        self,
        session_id: str,
        batch_calls: Sequence[ToolCallRecord],
        snapshot: CapabilitySnapshot,
        query: SessionQueryPort,
    ) -> None:
        self._session_id = session_id
        self._batch_calls = batch_calls
        self._snapshot = snapshot
        self._query = query
        self._history: tuple[tuple[ReviewInput, ...], tuple[ReviewStep, ...]] | None = None
        self._siblings: list[_CachedSibling | None] = [None] * len(batch_calls)

    def history(self) -> tuple[tuple[ReviewInput, ...], tuple[ReviewStep, ...]]:
        if self._history is None:
            self._history = _recent_history(self._session_id, self._snapshot, self._query)
        return self._history

    def sibling(self, index: int) -> _CachedSibling:
        cached = self._siblings[index]
        if cached is not None:
            return cached
        raw = self._batch_calls[index]
        definition = self._snapshot.tools.get(raw.tool_name)
        identity = (
            definition.identity or definition.name if definition is not None else raw.tool_name
        )
        source = definition.source if definition is not None else "unknown"
        effect: ToolEffect = definition.execution_effect if definition is not None else "unknown"
        metadata = _definition_metadata(definition) if definition is not None else {}
        header = ReviewCall(
            tool_call_id=raw.tool_call_id,
            tool_name=raw.tool_name,
            identity=identity,
            source=source,
            effect=effect,
            batch_index=index,
        )
        cached = _CachedSibling(
            header=header,
            header_bytes=_header_bytes(header),
            arguments=raw.arguments,
            metadata=metadata,
        )
        self._siblings[index] = cached
        return cached

    def payload_bytes(self, index: int, *, limit: int) -> int:
        entry = self.sibling(index)
        if entry.payload_bytes is not None and (
            entry.payload_bytes <= entry.measured_limit or limit <= entry.measured_limit
        ):
            return entry.payload_bytes
        measure_limit = max(limit, CURRENT_CALL_MAX_BYTES)
        measured = _payload_bytes(entry.arguments, entry.metadata, limit=measure_limit)
        entry.payload_bytes = measured
        entry.measured_limit = measure_limit
        return measured

    def full_call(self, index: int) -> ReviewCall:
        entry = self.sibling(index)
        if entry.full is None:
            h = entry.header
            entry.full = ReviewCall(
                tool_call_id=h.tool_call_id,
                tool_name=h.tool_name,
                identity=h.identity,
                source=h.source,
                effect=h.effect,
                batch_index=h.batch_index,
                arguments=entry.arguments,
                metadata=entry.metadata,
            )
        return entry.full


def build_minimal_review_context(
    session: SessionSnapshot,
    call: ToolCallRecord,
    definition: ToolDefinition,
    file_scope: FileScope | None,
    *,
    batch_index: int,
) -> ReviewContext:
    """Build a minimal context without history reads or argument copies."""

    return ReviewContext(
        call=ReviewCall(
            tool_call_id=call.tool_call_id,
            tool_name=call.tool_name,
            identity=definition.identity or definition.name,
            source=definition.source,
            effect=definition.execution_effect,
            batch_index=batch_index,
            file_scope=file_scope,
        ),
        session_id=session.meta.session_id,
        session_kind=session.meta.kind,
        workspace=session.meta.workspace,
        approval_mode=session.meta.approval_mode,
        unattended=session.meta.unattended,
        active_modes=tuple(mode.mode_id for mode in session.modes.modes),
    )


def build_full_review_context(
    session: SessionSnapshot,
    call: ToolCallRecord,
    definition: ToolDefinition,
    file_scope: FileScope | None,
    *,
    batch_calls: Sequence[ToolCallRecord],
    batch_index: int,
    snapshot: CapabilitySnapshot,
    query: SessionQueryPort,
    batch_cache: ReviewBatchCache | None = None,
) -> ReviewContext | None:
    """Build a bounded context for semantic reviewers, or None when current call > 32 KiB.

    Size limits cover the call's identity/scope header plus compact UTF-8 JSON bytes of
    ``arguments`` and ``metadata``. Pass a batch-scoped ``ReviewBatchCache`` to reuse recent
    history and unmodified sibling measurements across calls in the same batch.
    """

    metadata = _definition_metadata(definition)
    current_header = ReviewCall(
        tool_call_id=call.tool_call_id,
        tool_name=call.tool_name,
        identity=definition.identity or definition.name,
        source=definition.source,
        effect=definition.execution_effect,
        batch_index=batch_index,
        file_scope=file_scope,
    )
    current_header_bytes = _header_bytes(current_header)
    payload_limit = CURRENT_CALL_MAX_BYTES - current_header_bytes
    if (
        batch_cache is not None
        and 0 <= batch_index < len(batch_calls)
        and batch_calls[batch_index].tool_call_id == call.tool_call_id
        and batch_calls[batch_index].arguments is call.arguments
    ):
        current_payload_bytes = batch_cache.payload_bytes(batch_index, limit=payload_limit)
    else:
        current_payload_bytes = _payload_bytes(call.arguments, metadata, limit=payload_limit)
    if current_payload_bytes > payload_limit:
        return None

    review_call = ReviewCall(
        tool_call_id=current_header.tool_call_id,
        tool_name=current_header.tool_name,
        identity=current_header.identity,
        source=current_header.source,
        effect=current_header.effect,
        batch_index=batch_index,
        file_scope=file_scope,
        arguments=call.arguments,
        metadata=metadata,
    )
    cache = batch_cache or ReviewBatchCache(session.meta.session_id, batch_calls, snapshot, query)
    batch, batch_truncated = _bounded_batch(
        batch_calls,
        cache=cache,
        current_call=review_call,
        current_header=current_header,
        current_total_bytes=current_header_bytes + current_payload_bytes,
        current_header_bytes=current_header_bytes,
        current_index=batch_index,
    )
    recent_inputs, recent_steps = cache.history()
    return ReviewContext(
        call=review_call,
        session_id=session.meta.session_id,
        session_kind=session.meta.kind,
        workspace=session.meta.workspace,
        approval_mode=session.meta.approval_mode,
        unattended=session.meta.unattended,
        active_modes=tuple(mode.mode_id for mode in session.modes.modes),
        batch=batch,
        batch_truncated=batch_truncated,
        recent_inputs=recent_inputs,
        recent_steps=recent_steps,
    )


def _bounded_batch(
    batch_calls: Sequence[ToolCallRecord],
    *,
    cache: ReviewBatchCache,
    current_call: ReviewCall,
    current_header: ReviewCall,
    current_total_bytes: int,
    current_header_bytes: int,
    current_index: int,
) -> tuple[tuple[ReviewCall, ...], bool]:
    items: list[ReviewCall] = []
    used_bytes = 0
    truncated = False
    for index, sibling in enumerate(batch_calls):
        remaining = BATCH_MAX_BYTES - used_bytes
        if index == current_index and sibling.tool_call_id == current_call.tool_call_id:
            if current_total_bytes <= remaining:
                items.append(current_call)
                used_bytes += current_total_bytes
            else:
                truncated = True
                if current_header_bytes <= remaining:
                    items.append(current_header)
                    used_bytes += current_header_bytes
            continue

        entry = cache.sibling(index)
        if remaining < entry.header_bytes:
            truncated = True
            continue
        payload_limit = remaining - entry.header_bytes
        if payload_limit >= 4:
            measured = cache.payload_bytes(index, limit=payload_limit)
            if measured <= payload_limit:
                items.append(cache.full_call(index))
                used_bytes += entry.header_bytes + measured
                continue
        truncated = True
        items.append(entry.header)
        used_bytes += entry.header_bytes
    return tuple(items), truncated


def _recent_history(
    session_id: str,
    snapshot: CapabilitySnapshot,
    query: SessionQueryPort,
) -> tuple[tuple[ReviewInput, ...], tuple[ReviewStep, ...]]:
    page = query.list_messages(session_id, limit=50)
    inputs: list[ReviewInput] = []
    steps: list[ReviewStep] = []
    input_bytes = 0
    step_bytes = 0
    for message in reversed(page.messages):
        if input_bytes < RECENT_INPUTS_MAX_BYTES:
            source = message.meta.get("session_input_source")
            if isinstance(source, str) and source in _REVIEW_INPUT_SOURCES:
                text = " ".join(redact_text(message.text).split())
                if text:
                    remaining = RECENT_INPUTS_MAX_BYTES - input_bytes
                    encoded = text.encode("utf-8")
                    if len(encoded) > remaining:
                        text = encoded[:remaining].decode("utf-8", errors="ignore")
                    if text:
                        inputs.append(
                            ReviewInput(
                                cast(
                                    Literal["user", "task", "delegation", "plugin", "host"],
                                    source,
                                ),
                                text,
                            )
                        )
                        input_bytes += len(text.encode("utf-8"))
        if (
            message.role == "tool_result"
            and len(steps) < RECENT_STEPS_MAX_COUNT
            and step_bytes < RECENT_STEPS_MAX_BYTES
            and isinstance(message.content, list)
        ):
            for block in reversed(message.content):
                if len(steps) >= RECENT_STEPS_MAX_COUNT or step_bytes >= RECENT_STEPS_MAX_BYTES:
                    break
                if not isinstance(block, dict):
                    continue
                name = block.get("name")
                if not isinstance(name, str) or not name:
                    continue
                tool_def = snapshot.tools.get(name)
                effect: ToolEffect = (
                    tool_def.execution_effect if tool_def is not None else "unknown"
                )
                result = block.get("result")
                raw_text = ""
                if isinstance(result, dict):
                    content = result.get("content", "")
                    if isinstance(content, str):
                        raw_text = content
                summary = " ".join(redact_text(raw_text).split())[:512]
                cost = len(name.encode("utf-8")) + len(summary.encode("utf-8"))
                if step_bytes + cost > RECENT_STEPS_MAX_BYTES:
                    remaining = RECENT_STEPS_MAX_BYTES - step_bytes - len(name.encode("utf-8"))
                    if remaining <= 0:
                        break
                    summary = summary.encode("utf-8")[:remaining].decode("utf-8", errors="ignore")
                    cost = len(name.encode("utf-8")) + len(summary.encode("utf-8"))
                steps.append(ReviewStep(name, effect, bool(block.get("is_error")), summary))
                step_bytes += cost
    inputs.reverse()
    steps.reverse()
    return tuple(inputs), tuple(steps)
