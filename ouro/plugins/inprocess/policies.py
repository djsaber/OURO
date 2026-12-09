"""Adapt SDK policy callbacks to core policy interfaces."""

from __future__ import annotations

from types import MappingProxyType

from ouro.core.continuations import ContinuationDecision, ContinuationPolicyRegistration
from ouro.core.prompt_policies import (
    PromptAttachmentMetadata,
    PromptPolicyCall,
    PromptPolicyDecision,
    PromptPolicyRegistration,
)
from ouro.core.tool_policies import ToolPolicyCall, ToolPolicyDecision, ToolPolicyRegistration
from ouro.core.turn_policies import (
    TurnCompletionCandidate,
    TurnPolicyDecision,
    TurnPolicyRegistration,
)
from ouro.plugins.harness_calls import invoke_plugin_callback
from ouro.plugins.inprocess.callback_inputs import sdk_value
from ouro.plugins.inprocess.session_controls import from_sdk_control_transitions
from ouro.sdk.plugins import v8 as sdk


def adapt_continuation_policy(
    contribution: sdk.ContinuationPolicyContribution,
    *,
    owner_id: str,
) -> ContinuationPolicyRegistration:
    async def handler(outcome) -> ContinuationDecision:
        sdk_outcome = sdk_value(
            sdk.RunOutcome, outcome, usage=MappingProxyType(dict(outcome.usage))
        )
        raw, change = await invoke_plugin_callback(
            contribution.handler,
            sdk_outcome,
            snapshot=outcome.harness,
            owner_id=owner_id,
            writable=True,
        )
        if not isinstance(raw, sdk.ContinuationDecision):
            raise TypeError("continuation policy must return ContinuationDecision")
        return ContinuationDecision(
            harness_change=change,
            action=raw.action,
            prompt=raw.prompt,
            mode=raw.mode,
            title=raw.title,
            role=raw.role,
            semantic_tag=raw.semantic_tag,
            coalesce_key=raw.coalesce_key,
            reason=raw.reason,
            session_control_transitions=from_sdk_control_transitions(
                raw.session_control_transitions
            ),
        )

    return ContinuationPolicyRegistration(
        plugin_id="",
        policy_id=contribution.id,
        handler=handler,
        priority=contribution.priority,
        timeout_seconds=contribution.timeout_seconds,
        active_when_controller_id=contribution.active_when,
    )


def adapt_tool_policy(
    contribution: sdk.ToolPolicyContribution,
    *,
    owner_id: str,
) -> ToolPolicyRegistration:
    async def handler(call: ToolPolicyCall) -> ToolPolicyDecision:
        raw, change = await invoke_plugin_callback(
            contribution.handler,
            sdk_value(sdk.ToolPolicyCall, call, arguments=MappingProxyType(dict(call.arguments))),
            snapshot=call.harness,
            owner_id=owner_id,
            writable=False,
        )
        if not isinstance(raw, sdk.ToolPolicyDecision):
            raise TypeError("tool policy must return ToolPolicyDecision")
        return ToolPolicyDecision.model_validate(raw, from_attributes=True)

    return ToolPolicyRegistration(
        plugin_id="",
        policy_id=contribution.id,
        handler=handler,
        priority=contribution.priority,
        timeout_seconds=contribution.timeout_seconds,
        active_when_controller_id=contribution.active_when,
    )


def adapt_prompt_policy(
    contribution: sdk.PromptPolicyContribution,
    *,
    owner_id: str,
) -> PromptPolicyRegistration:
    async def handler(call: PromptPolicyCall) -> PromptPolicyDecision:
        raw, change = await invoke_plugin_callback(
            contribution.handler,
            sdk_value(
                sdk.PromptPolicyCall,
                call,
                attachments=tuple(
                    sdk_value(sdk.PromptAttachmentMetadata, item)
                    for item in call.attachments
                    if isinstance(item, PromptAttachmentMetadata)
                ),
                skill_activation=(
                    sdk_value(sdk.PromptSkillActivationMetadata, call.skill_activation)
                    if call.skill_activation is not None
                    else None
                ),
                execution_contracts=MappingProxyType(dict(call.execution_contracts)),
            ),
            snapshot=call.harness,
            owner_id=owner_id,
            writable=False,
        )
        if not isinstance(raw, sdk.PromptPolicyDecision):
            raise TypeError("prompt policy must return PromptPolicyDecision")
        return PromptPolicyDecision.model_validate(raw, from_attributes=True)

    return PromptPolicyRegistration(
        plugin_id="",
        policy_id=contribution.id,
        handler=handler,
        priority=contribution.priority,
        timeout_seconds=contribution.timeout_seconds,
        active_when_controller_id=contribution.active_when,
    )


def adapt_turn_policy(
    contribution: sdk.TurnPolicyContribution,
    *,
    owner_id: str,
) -> TurnPolicyRegistration:
    async def handler(candidate: TurnCompletionCandidate) -> TurnPolicyDecision:
        raw, change = await invoke_plugin_callback(
            contribution.handler,
            sdk_value(sdk.TurnCompletionCall, candidate),
            snapshot=candidate.harness,
            owner_id=owner_id,
            writable=False,
        )
        if not isinstance(raw, sdk.TurnPolicyDecision):
            raise TypeError("turn policy must return TurnPolicyDecision")
        return TurnPolicyDecision.model_validate(raw, from_attributes=True)

    return TurnPolicyRegistration(
        plugin_id="",
        policy_id=contribution.id,
        handler=handler,
        priority=contribution.priority,
        timeout_seconds=contribution.timeout_seconds,
        active_when_controller_id=contribution.active_when,
    )
