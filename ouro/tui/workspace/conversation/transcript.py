"""Project session messages and activities into transcript entries."""

from collections.abc import Iterable, Iterator
from dataclasses import replace
from typing import Any, Literal, cast

from ouro.kernel.message import MessageRecord, is_user_input
from ouro.serialization.input import InputContent, InputFile
from ouro.tui.runtime.decoders import timestamp
from ouro.tui.runtime.models import CompactionRecord, RuntimeToolCallActivity
from ouro.tui.runtime.status import RunPresentation
from ouro.tui.terminal.presentation import reference_labels
from ouro.tui.workspace.conversation.history_models import (
    CompactionPresentation,
    MessageSource,
    TranscriptEntry,
)
from ouro.tui.workspace.conversation.markdown_stream import split_markdown_blocks


def blocks(message: MessageRecord, kind: str) -> Iterator[dict[str, Any]]:
    if isinstance(message.content, list):
        for block in message.content:
            if block["type"] == kind:
                yield block


def tool_outcome(
    tool: RuntimeToolCallActivity, block: dict[str, Any], message: MessageRecord
) -> RuntimeToolCallActivity:
    result = block["result"]
    details = result if isinstance(result, dict) else {}
    started = timestamp(details.get("started_at") or block.get("started_at")) or tool.started_at
    return replace(
        tool,
        status=block.get("status") or ("failed" if block.get("is_error") else "completed"),
        result_data=details.get("structured", {}),
        is_error=bool(block.get("is_error")),
        started_at=started,
        ended_at=timestamp(details.get("ended_at")) or (message.created_at if started else None),
    )


def _tool_activities_from_messages(
    messages: Iterable[MessageRecord],
) -> dict[tuple[str | None, str | None, str], RuntimeToolCallActivity]:
    """Match native requests and outcomes within their owning run and batch."""
    activities: dict[tuple[str | None, str | None, str], RuntimeToolCallActivity] = {}
    for message in messages:
        if isinstance(message.content, str):
            continue
        if message.role == "assistant":
            for index, call in enumerate(blocks(message, "tool_call")):
                key = (message.run_id, call.get("batch_id", message.turn_id), call["tool_call_id"])
                arguments = call["arguments"]
                activities[key] = RuntimeToolCallActivity(
                    batch_id=call.get("batch_id", message.turn_id),
                    id=call["tool_call_id"],
                    name=call["name"],
                    status="unknown_outcome",
                    index=call.get("index", index),
                    arguments=arguments if isinstance(arguments, dict) else {},
                    requested_at=message.created_at,
                )
        elif message.role == "tool_result":
            for block in blocks(message, "tool_result"):
                key = (
                    message.run_id,
                    block.get("batch_id", message.turn_id),
                    block["tool_call_id"],
                )
                if activity := activities.get(key):
                    activities[key] = tool_outcome(activity, block, message)
    return activities


def _references(message: MessageRecord, key: str) -> list[dict[str, Any]]:
    body = message.meta.get("input")
    return cast(list[dict[str, Any]], body.get(key, [])) if isinstance(body, dict) else []


def attachments_for(message: MessageRecord) -> list[dict[str, Any]]:
    return _references(message, "attachments")


def skills_for(message: MessageRecord) -> list[dict[str, Any]]:
    from ouro.serialization.messages import SkillActivationContent

    refs = _references(message, "skills")
    if refs and all(ref.get("package") for ref in refs):
        return refs
    # Older clients only persisted the resolved identity on the activation block.
    return [
        SkillActivationContent(**block).reference().model_dump(mode="json")
        for block in blocks(message, "skill_activation")
    ] or refs


def _compaction_presentation(
    *,
    compaction_id: str | None = None,
    covered_message_count: int,
    tokens_before: int | None,
    tokens_after: int | None,
    duration_seconds: float | None,
) -> CompactionPresentation:
    tokens_reduced: int | None = None
    if (
        tokens_before is not None
        and tokens_after is not None
        and (tokens_before > 0 or tokens_after > 0)
    ):
        tokens_reduced = max(0, tokens_before - tokens_after)
    return CompactionPresentation(
        compaction_id=compaction_id,
        covered_message_count=covered_message_count,
        tokens_reduced=tokens_reduced,
        duration_seconds=duration_seconds,
    )


def is_direct_user_input(message: MessageRecord) -> bool:
    """Allow /edit for manual input, scheduled prompts and standalone input receipts."""
    return is_user_input(message.role, message.input_id, message.meta) and (
        message.role == "harness" or message.meta.get("session_input_source") in ("user", "task")
    )


def editable_input_content(
    message: MessageRecord, attachments: tuple[InputFile, ...] | list[dict[str, Any]]
) -> InputContent:
    """Restore editor elements without turning display labels or harness notices into user text."""

    body = message.meta.get("input")
    text = message.text
    if message.role == "harness":
        authored = body.get("text") if isinstance(body, dict) else None
        text = authored if isinstance(authored, str) else ""
    return InputContent(
        text=text,
        attachments=cast(Any, attachments),
        sessions=cast(Any, _references(message, "sessions")),
        skills=cast(Any, skills_for(message)),
    )


def delegation_input_id(message: MessageRecord) -> str | None:
    identity = message.meta.get("delegation_id")
    return (
        identity
        if message.meta.get("session_input_source") == "delegation" and isinstance(identity, str)
        else None
    )


def _agent_message_source(message: MessageRecord) -> MessageSource | None:
    if message.meta.get("semantic_tag") == "subagent-task" and delegation_input_id(message):
        return MessageSource("Main")
    if message.meta.get("session_input_source") != "host":
        return None
    host = message.meta.get("host_source_id")
    if not isinstance(host, str) or not host.startswith("ouro.subagents/"):
        return None
    if message.meta.get("semantic_tag") == "subagent-message":
        return MessageSource("Main")
    if message.meta.get("semantic_tag") == "subagent-result":
        attributes = message.meta.get("semantic_attributes")
        if not isinstance(attributes, dict):
            return None
        name = attributes.get("nickname") or attributes.get("agent_name")
        delegation_id = attributes.get("delegation_id")
        if isinstance(name, str) and isinstance(delegation_id, str):
            return MessageSource(name, delegation_id)
    return None


def _input_transcript_entry(
    message: MessageRecord,
    *,
    show_harness_messages: bool,
) -> TranscriptEntry | None:
    """Project model inputs and Driver receipts into the visible transcript."""
    kind: Literal["user", "harness"]
    if is_user_input(message.role, message.input_id, message.meta):
        kind = "user"
    elif show_harness_messages and (
        message.role == "harness"
        or any(b.get("producer") == "driver" for b in blocks(message, "tool_result"))
    ):
        kind = "harness"
    else:
        return None
    text, reference_start = _user_message_presentation(
        message, include_harness_content=show_harness_messages
    )
    if not text:
        return None
    return TranscriptEntry(
        kind=kind,
        text=text,
        created_at=message.created_at,
        run_id=message.run_id,
        reference_start=reference_start,
        message_source=_agent_message_source(message) if kind == "harness" else None,
        source_sequence=message.seq,
        message_id=message.message_id,
        direct_user_input=is_direct_user_input(message),
    )


def _answer_entries(message: MessageRecord) -> Iterable[TranscriptEntry]:
    for block in split_markdown_blocks(message.text):
        yield TranscriptEntry(
            kind="assistant", text=block, run_id=message.run_id, source_sequence=message.seq
        )


def project_transcript_entries(
    messages: tuple[MessageRecord, ...],
    compactions: tuple[CompactionRecord, ...] = (),
    runs: tuple[RunPresentation, ...] = (),
    *,
    mutable_tool_call_keys: frozenset[tuple[str | None, str | None, str]] = frozenset(),
    show_harness_messages: bool = False,
    hide_inherited: bool = False,
) -> tuple[TranscriptEntry, ...]:
    """Build immutable history away from Textual's event loop.

    Entries are bucketed directly at their message boundary. This preserves the
    canonical message → Run summary → compaction order without constructing and
    sorting an intermediate list of ordering tuples.
    """

    requests = {request.message_id: request for run in runs for request in run.requests}
    visible_messages = (
        tuple(message for message in messages if "source_message_id" not in message.meta)
        if hide_inherited
        else messages
    )
    tool_activities = _tool_activities_from_messages(visible_messages)
    message_entries: list[list[TranscriptEntry]] = [[] for _ in messages]
    message_positions = {message.message_id: index for index, message in enumerate(messages)}
    last_message_by_run: dict[str, int] = {}

    for message in visible_messages:
        message_index = message_positions[message.message_id]
        entries = message_entries[message_index]
        if message.role != "assistant":
            entry = _input_transcript_entry(message, show_harness_messages=show_harness_messages)
            if entry is not None:
                entries.append(entry)
            elif message.role == "harness":
                continue
        if message.run_id is not None:
            last_message_by_run[message.run_id] = message_index
        if message.role != "assistant":
            continue

        request = requests.get(message.message_id)
        if message.reasoning_text:
            entries.append(
                TranscriptEntry(
                    kind="assistant",
                    reasoning=message.reasoning_text,
                    run_id=message.run_id,
                    source_sequence=message.seq,
                    reasoning_seconds=(request.reasoning_seconds if request is not None else None),
                )
            )
        entries.extend(_answer_entries(message))
        for call in blocks(message, "tool_call"):
            key = (message.run_id, call.get("batch_id", message.turn_id), call["tool_call_id"])
            if key in mutable_tool_call_keys:
                continue
            activity = tool_activities.get(key)
            if activity is not None:
                entries.append(
                    TranscriptEntry(
                        kind="tool",
                        run_id=message.run_id,
                        tool=activity,
                        source_sequence=message.seq,
                    )
                )

    for run in runs:
        boundary_index = last_message_by_run.get(run.run_id)
        if boundary_index is None or run.duration_seconds is None:
            continue
        message_entries[boundary_index].append(
            TranscriptEntry(
                kind="run",
                run_id=run.run_id,
                run=run,
                source_sequence=messages[boundary_index].seq,
            )
        )

    for compaction in compactions:
        boundary_index = message_positions.get(compaction.through_message_id)
        if boundary_index is None:
            raise ValueError(
                f"compaction {compaction.compaction_id} references missing history "
                f"boundary {compaction.through_message_id}"
            )
        message_entries[boundary_index].append(
            TranscriptEntry(
                kind="compaction",
                source_sequence=messages[boundary_index].seq,
                compaction=_compaction_presentation(
                    compaction_id=compaction.compaction_id,
                    covered_message_count=compaction.covered_message_count,
                    tokens_before=compaction.estimated_tokens_before,
                    tokens_after=(compaction.metrics_after or {}).get("estimated_input_tokens"),
                    duration_seconds=compaction.duration_seconds,
                ),
            )
        )

    return tuple(entry for entries in message_entries for entry in entries)


def _user_message_presentation(
    message: MessageRecord, *, include_harness_content: bool = False
) -> tuple[str, int | None]:
    """Keep copy text intact while identifying its semantic reference suffix."""
    attachments = attachments_for(message)
    text = message.text
    if message.role == "tool_result":
        from ouro.kernel.provider_input import provider_message

        text = "".join(
            b["text"] for b in provider_message(message)["content"] if b["type"] == "text"
        )
    sessions = _references(message, "sessions")
    skills = skills_for(message)
    if not attachments and not sessions and not skills and isinstance(message.content, str):
        return text, None
    elements = sorted(
        (*attachments, *skills, *sessions),
        key=lambda item: (item.get("text_offset", 0), item.get("order", 0)),
    )
    if message.role == "harness" and not include_harness_content:
        text = ""
    if not elements:
        return text, None
    prefix = f"{text}\n" if text.strip() else ""
    return prefix + reference_labels(item.get("title") or item["name"] for item in elements), len(
        prefix
    )
