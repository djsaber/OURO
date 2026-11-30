from __future__ import annotations

from ouro.application.usage import UsageService
from ouro.core.harness_calls import HarnessCallSnapshot
from ouro.core.session_commits import SessionCommitConflict
from ouro.core.session_ports import SessionHarnessReader
from ouro.core.state import RunRecord, SessionRecord


def capture_harness(
    store: SessionHarnessReader,
    session_id: str,
    *,
    run: RunRecord | None = None,
    usage_service: UsageService | None = None,
) -> HarnessCallSnapshot:
    """Capture one stage's business state under a short, consistent read boundary."""
    return capture_session_harness(store, session_id, run=run, usage_service=usage_service)[1]


def capture_session_harness(
    store: SessionHarnessReader,
    session_id: str,
    *,
    run: RunRecord | None = None,
    usage_service: UsageService | None = None,
) -> tuple[SessionRecord, HarnessCallSnapshot]:
    """Read the Session preconditions and callback snapshot at the same boundary."""

    with store.session_read(session_id):
        session, version = store.load_session_harness(session_id)
        if run is not None and run.history_epoch != session.history_epoch:
            raise SessionCommitConflict("Run belongs to withdrawn Session history")
        return session, HarnessCallSnapshot(
            session_id=session_id,
            harness_version=version.version_id,
            history_epoch=session.history_epoch,
            last_message_id=session.last_message_id,
            run_id=run.run_id if run is not None else None,
            state=version.state,
            run_controls=run.control_bindings if run is not None else (),
            usage_tokens=(
                usage_service.session_scope_tokens(session_id)
                if usage_service is not None
                else None
            ),
        )
