from dataclasses import dataclass
from typing import Any

from ouro.kernel.message import AtomicFrame, MessageRecord, context_frames, public_message
from ouro.kernel.ports.storage import ContextQueryPort
from ouro.kernel.session import SessionSnapshot


def compaction_message(summary: str) -> MessageRecord:
    return MessageRecord(
        "harness", summary, kind="summary", meta={"semantic_tag": "conversation-summary"}
    )


@dataclass(frozen=True)
class HistoryPrefix:
    """Closed frames in provider order, including any leading summary."""

    sizes: tuple[int, ...] = ()
    message_count: int = 0
    manifest: tuple[dict[str, Any], ...] = ()


@dataclass
class RunHistory:
    """Committed input retained only while one attempt owns the session."""

    key: tuple[str, int, str | None] | None = None
    messages: tuple[MessageRecord, ...] = ()
    frames: tuple[AtomicFrame, ...] = ()
    prefix: HistoryPrefix = HistoryPrefix()

    def can_reuse(self, index: int, frame: AtomicFrame) -> bool:
        """Only closed frames with their original messages in ledger order are stable."""
        if index >= len(self.frames) - 1:
            return False
        original = self.frames[index]
        return frame is original or (
            len(frame.messages) == len(original.messages)
            and all(a is b for a, b in zip(frame.messages, original.messages, strict=True))
        )

    def load(self, query: ContextQueryPort, session: SessionSnapshot) -> None:
        sid = session.meta.session_id
        compaction_id = session.state.active_compaction_id
        key = (sid, session.state.history_epoch, compaction_id)
        if key != self.key:
            self.messages = self.frames = ()
            self.prefix = HistoryPrefix()
            self.key = key
        if self.messages and self.messages[-1].message_id == session.state.last_message_id:
            return
        added = []
        cursor = self.messages[-1].seq if self.messages else 0
        if compaction_id and not cursor:
            cursor, summary = query.compaction_boundary(sid, compaction_id)
            if not self.messages:
                added.append(compaction_message(summary))
        while True:
            page = query.list_messages(sid, after_seq=cursor)
            added.extend(public_message(m) for m in page.messages)
            if page.next_after_seq is None:
                break
            cursor = page.next_after_seq
        # Only the last atomic frame can grow (e.g. a tool result or batched input).
        tail = self.frames[-1].messages if self.frames else ()
        self.frames = self.frames[:-1] + context_frames(tail + tuple(added))
        self.messages += tuple(added)
