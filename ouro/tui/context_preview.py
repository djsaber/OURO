from __future__ import annotations

from rich.text import Text

from ouro.application.contracts.sessions import SessionContextSnapshot
from ouro.core.messages import MessageRecord, ModelMessage
from ouro.tui.conversation.history_models import TranscriptEntry


def format_context_preview(snapshot: SessionContextSnapshot | None) -> TranscriptEntry:
    if snapshot is None:
        return TranscriptEntry(
            kind="notice", text="No model request has been prepared for this conversation."
        )
    context = snapshot.provider_context
    output = Text()
    output.append("[SYSTEM]", style="ouro.accent")
    output.append("\n" + context.system_prompt + "\n\n")
    output.append("[MESSAGES]", style="ouro.accent")
    calls: dict[str, tuple[int, int]] = {}
    for message in context.messages:
        _append_message(output, message, calls)
    if snapshot.response is not None:
        _append_message(output, snapshot.response, calls)
    output.append("\n\n")
    output.append("[TOOLS]", style="ouro.accent")
    for tool in context.tools:
        description = " ".join(tool.get("description", "").splitlines())
        output.append(f"\n- {tool['name']}: {description}")
    return TranscriptEntry(
        kind="command", text=output.plain, text_spans=tuple(output.spans), truncate_lines=True
    )


def _append_message(
    output: Text, message: ModelMessage | MessageRecord, calls: dict[str, tuple[int, int]]
) -> None:
    if message.role == "tool_result":
        result = message.tool_result
        if result is not None and result.producer.kind == "model":
            span = calls.pop(result.tool_call_id, None)
            if span is not None:
                if result.is_error:
                    output.stylize("ouro.failure", *span)
                return
        output.append("\n- Tool: ")
        if result is not None:
            output.append(
                f"[{result.tool_name}]", style="ouro.failure" if result.is_error else None
            )
        return

    if message.role == "assistant":
        calls.clear()
    output.append("\n- ")
    output.append(
        message.role.capitalize() + ":", style="ouro.accent" if message.role == "user" else None
    )
    output.append(" ")
    parts = []
    for block in message.content:
        if block.type == "text":
            parts.append(block.text)
        elif block.type == "skill_activation":
            parts.append(block.render())
        else:
            parts.append("[image]")
    output.append(" ".join("".join(parts).splitlines()).strip())
    if message.tool_calls:
        output.append("\n- Tool: ")
    for index, call in enumerate(message.tool_calls):
        if index:
            output.append(" ")
        start = len(output)
        output.append(f"[{call.name}]")
        calls[call.id] = (start, len(output))
