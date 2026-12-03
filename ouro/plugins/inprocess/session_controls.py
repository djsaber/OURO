"""Map SDK session control contributions and transition requests to the host."""

from __future__ import annotations

from ouro.core.session_controller_registry import (
    SessionController,
    SessionControllerCall,
    SessionControllerOutput,
)
from ouro.core.session_controls import SessionControlClaim, SessionControlTransitionRequest
from ouro.plugins.harness_calls import invoke_plugin_callback
from ouro.sdk.plugins import v8 as sdk


def from_sdk_control_transitions(
    transitions: tuple[sdk.SessionControlTransition, ...],
) -> list[SessionControlTransitionRequest]:
    return [
        SessionControlTransitionRequest(
            action=item.action,
            controller_id=item.controller_id,
            activation_id=item.activation_id,
            replace_activation_ids=list(item.replace_activation_ids),
            expected_session_revision=item.expected_session_revision,
            payload=item.payload,
            reason=item.reason,
        )
        for item in transitions
    ]


def adapt_session_controller(
    contribution: sdk.SessionControllerContribution,
    *,
    owner_id: str,
) -> SessionController:
    async def invoke(handler, call: SessionControllerCall):
        raw, change = await invoke_plugin_callback(
            handler,
            sdk.SessionControllerCall(
                session_id=call.session_id,
                session_kind=call.session_kind,
                activation_id=call.activation_id,
                controller_id=call.controller_id,
                action=call.action,
                replacement_controller_id=call.replacement_controller_id,
                payload=call.payload,
                reason=call.reason,
                workspace=call.workspace,
            ),
            snapshot=call.harness,
            owner_id=owner_id,
            writable=True,
        )
        if not isinstance(raw, sdk.SessionControllerOutput):
            raise TypeError("session controller handler must return SessionControllerOutput")
        return SessionControllerOutput(
            harness_change=change,
            output=raw.output,
            data=dict(raw.data),
            usage_scope=raw.usage_scope,
        )

    return SessionController(
        controller_id=contribution.id,
        description=contribution.description,
        claims=tuple(
            SessionControlClaim(domain=claim.domain, access=claim.access)
            for claim in contribution.claims
        ),
        activate_handler=lambda call: invoke(contribution.activate, call),
        deactivate_handler=lambda call: invoke(contribution.deactivate, call),
        timeout_seconds=contribution.timeout_seconds,
    )
