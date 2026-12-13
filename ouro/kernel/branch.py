"""Select canonical branch boundaries and the mode state each retained boundary permits."""

from .errors import ConflictError, MissingRecordError
from .message import MessageRecord
from .session import SessionFork, SessionModeState


def select(
    messages: list[MessageRecord], fork: SessionFork
) -> tuple[list[MessageRecord], tuple[str, ...]]:
    """Keep complete tool exchanges and all messages in the same accepted input batch."""
    position = {m.message_id: i for i, m in enumerate(messages)}
    if fork.point is not None and fork.point not in position:
        raise MissingRecordError(fork.point)
    index = position[fork.point] if fork.point is not None else len(messages) - 1
    refs: tuple[str, ...] = ()
    if fork.before_input:
        if index < 0:
            raise ConflictError("Select a user input to fork its draft")
        item = messages[index]
        if item.role != "user" and not (
            item.meta.get("semantic_tag") == "attachments" and item.input_id
        ):
            raise ConflictError("Select a user input to fork its draft")
        batch = item.meta.get("session_input_batch_id")
        end = index + 1
        while (
            index > 0 and batch and messages[index - 1].meta.get("session_input_batch_id") == batch
        ):
            index -= 1
        refs = tuple(dict.fromkeys(rid for msg in messages[index:end] for rid in msg.resource_ids))
        index -= 1
    if index < 0:
        return [], refs
    spans: dict[int, int] = {}
    pending: dict[tuple[str | None, str | None, str], int] = {}
    for i, msg in enumerate(messages):
        if not isinstance(msg.content, list):
            continue
        for block in msg.content:
            cid = block.get("tool_call_id")
            if not isinstance(cid, str):
                continue
            key = msg.run_id, msg.turn_id, cid
            if block.get("type") == "tool_call":
                pending[key] = i
            elif block.get("type") == "tool_result" and block.get("producer", "model") == "model":
                start = pending.pop(key, None)
                if start is not None:
                    spans[start] = i
    for start in pending.values():
        spans[start] = len(messages)
    end, previous = 0, -1
    for i, msg in enumerate(messages):
        end = max(end, spans.get(i, i))
        batch = msg.meta.get("session_input_batch_id")
        if (
            batch
            and i + 1 < len(messages)
            and batch == messages[i + 1].meta.get("session_input_batch_id")
        ):
            end = max(end, i + 1)
        if i < end:
            continue
        if i >= index:
            return messages[: i + 1], refs
        previous = i
    if fork.kind == "side":
        return messages[: previous + 1], refs
    nearest = messages[previous].message_id if previous >= 0 else "none"
    raise ConflictError(
        "Branch point is in an incomplete tool exchange. "
        f"Nearest previous legal message id: {nearest}"
    )


def branch_modes(state: SessionModeState) -> SessionModeState:
    for mode in state.modes:
        if mode.branch_policy == "reject":
            raise ConflictError(
                f"Session mode {mode.mode_id} does not permit a branch at this boundary"
            )
    return SessionModeState(tuple(mode for mode in state.modes if mode.branch_policy == "copy"))
