from collections.abc import Iterable
from typing import Literal, cast

from ouro.config import (
    REASONING_EFFORT_PRESETS,
    REASONING_SUMMARY_PRESETS,
    EndpointReasoningConfig,
    reasoning_effort_preset,
    reasoning_summary_preset,
)
from ouro.config.provider_models import (
    validate_media_protocol_compatibility,
    validate_reasoning_protocol_compatibility,
    validate_reasoning_summary_preset,
)
from ouro.config.views import ProviderEndpointView, ProviderView
from ouro.kernel.context import ContextBudget
from ouro.kernel.errors import ConfigError
from ouro.tui.runtime.models import TuiEndpointConfiguration
from ouro.tui.terminal.theme import DEFAULT_TUI_THEME, TuiTheme, theme_for
from ouro.tui.ui.form import (
    FieldSpec,
    FormScreen,
    SaveAction,
    json_object,
    json_summary,
    json_text,
    positive_int,
)
from ouro.tui.ui.menu_parts import Choice
from ouro.tui.workflows.model_choices import SUMMARY_LABELS
from ouro.tui.workflows.provider_forms import _service_notice_choices

_REASONING_EFFORT_PRESET_LABELS = {
    "none": "No controls",
    "always-on": "Always on",
    "openai-chat-completions-effort": "OpenAI Chat Completions effort",
    "openai-responses-effort": "OpenAI Responses effort",
    "thinking-toggle": "Thinking switch (thinking)",
    "enable-thinking-toggle": "Thinking switch (enable_thinking)",
    "anthropic-messages-adaptive-effort": "Anthropic Messages adaptive effort",
}


_REASONING_SUMMARY_PRESET_LABELS = {
    "none": "None",
    "openai-responses": "OpenAI Responses auto / concise / detailed",
    "anthropic-messages": "Anthropic Messages summarized / omitted",
}


class EndpointConfigurationScreen(FormScreen[TuiEndpointConfiguration]):
    """Edit an endpoint through the shared grouped inline-edit menu."""

    # Stable menu ids and labels for the boolean fields of an endpoint draft.
    _CAPABILITIES = {
        "endpoint-tools": ("supports_tools", "Tools"),
        "endpoint-image-input": ("supports_image_input", "Image input"),
        "endpoint-audio-input": ("supports_audio_input", "Audio input"),
        "endpoint-video-input": ("supports_video_input", "Video input"),
        "endpoint-streaming": ("supports_streaming", "Streaming"),
        "endpoint-inline-system-messages": (
            "supports_inline_system_messages",
            "Inline system messages",
        ),
        "endpoint-structured-output": ("supports_structured_output", "Structured output"),
    }

    def __init__(
        self,
        provider: ProviderView,
        existing: ProviderEndpointView | None = None,
        *,
        theme: TuiTheme = DEFAULT_TUI_THEME,
    ) -> None:
        self._initial_tui_theme = theme
        self._provider = provider
        self._existing = existing
        request_options = json_text(existing.request_options if existing is not None else {})
        reasoning = existing.reasoning if existing is not None else EndpointReasoningConfig()
        values = {
            "endpoint-display-name": (
                existing.display_name if existing is not None and existing.display_name else ""
            ),
            "endpoint-model-id": existing.model_id if existing is not None else "",
            "endpoint-context-window": str(
                existing.context_window if existing is not None else 1_000_000
            ),
            "endpoint-max-output": (
                str(existing.max_output_tokens)
                if existing is not None and existing.max_output_tokens is not None
                else ""
            ),
            "endpoint-reasoning-config": _reasoning_text(reasoning),
            "endpoint-reasoning-field": existing.reasoning_text_field or "" if existing else "",
            "endpoint-request-options": request_options,
        }
        source = (
            existing
            if existing is not None
            else TuiEndpointConfiguration(
                display_name=None, model_id="", context_window=1_000_000, max_output_tokens=None
            )
        )
        toggles = {
            choice_id: bool(getattr(source, field))
            for choice_id, (field, _) in self._CAPABILITIES.items()
        }

        super().__init__(
            title="EDIT ENDPOINT" if existing else "ADD ENDPOINT",
            values=values,
            toggles=toggles,
            save=SaveAction("endpoint-save"),
        )

    async def activate(self, key: str) -> None:
        if key == "endpoint-reasoning-effort":
            await self._select_reasoning_effort()
        elif key == "endpoint-reasoning-summary":
            await self._select_reasoning_summary()

    async def _select_reasoning_effort(self) -> None:
        selected = await self.pick(
            "EFFORT",
            self._reasoning_effort_choices(),
            initial_value=self._reasoning_effort_preset_name(),
        )
        if selected not in REASONING_EFFORT_PRESETS:
            return
        try:
            current = _reasoning_config(self.values["endpoint-reasoning-config"])
        except ValueError:
            current = EndpointReasoningConfig()
        self.values["endpoint-reasoning-config"] = _reasoning_text(
            current.with_effort_preset(selected)
        )

    def _reasoning_effort_preset_name(self) -> str | None:
        try:
            current = _reasoning_config(self.values["endpoint-reasoning-config"])
        except ValueError:
            return None
        current.capability.supported_summaries = ()
        current.capability.default.summary = None
        if current.profile is not None:
            current.profile.summary = {}
            if not current.profile.effort:
                current.profile = None
        for name in REASONING_EFFORT_PRESETS:
            preset = reasoning_effort_preset(name)
            if preset == current:
                return name
        return None

    async def _select_reasoning_summary(self) -> None:
        current = _reasoning_config(self.values["endpoint-reasoning-config"])
        capability = current.capability
        theme = theme_for(self)
        choices: list[Choice] = []
        for name, summaries in REASONING_SUMMARY_PRESETS.items():
            preset = reasoning_summary_preset(name)
            try:
                validate_reasoning_summary_preset(self._provider.protocol, preset.capability)
                validate_reasoning_protocol_compatibility(self._provider.protocol, preset)
            except ValueError:
                incompatible = True
            else:
                incompatible = False
            choices.append(
                Choice(
                    f"preset:{name}",
                    _REASONING_SUMMARY_PRESET_LABELS[name],
                    trailing="Not supported by this provider" if incompatible else "",
                    group="PRESETS",
                    disabled=incompatible,
                    marker=(
                        theme.selected_choice_marker
                        if summaries == capability.supported_summaries
                        and (
                            (current.profile.summary if current.profile else {})
                            == (preset.profile.summary if preset.profile else {})
                        )
                        else ""
                    ),
                )
            )
        selected = await self.pick(
            "SUMMARY",
            tuple(choices),
            initial_value=next((choice.value for choice in choices if choice.marker), None),
        )
        if selected is None:
            return
        self.values["endpoint-reasoning-config"] = _reasoning_text(
            current.with_summary_preset(selected.removeprefix("preset:"))
        )

    def _reasoning_effort_choices(self) -> tuple[Choice, ...]:
        theme = theme_for(self)
        current_name = self._reasoning_effort_preset_name()
        choices: list[Choice] = []
        if current_name is None:
            choices.append(
                Choice(
                    "custom-reasoning-config",
                    "Custom settings",
                    trailing=_reasoning_effort_description(
                        self.values["endpoint-reasoning-config"], theme=theme
                    ),
                    group="CURRENT",
                    disabled=True,
                    marker=theme.selected_choice_marker,
                )
            )
        for name in REASONING_EFFORT_PRESETS:
            reasoning = reasoning_effort_preset(name)
            try:
                validate_reasoning_protocol_compatibility(self._provider.protocol, reasoning)
            except ValueError:
                incompatible = True
            else:
                incompatible = False
            choices.append(
                Choice(
                    name,
                    _REASONING_EFFORT_PRESET_LABELS[name],
                    trailing=(
                        "Not supported by this provider"
                        if incompatible
                        else _reasoning_effort_capability_description(reasoning, theme=theme)
                    ),
                    group="PRESETS",
                    disabled=incompatible,
                    marker=(theme.selected_choice_marker if name == current_name else ""),
                )
            )
        return tuple(choices)

    def draft(self) -> TuiEndpointConfiguration:
        display_name = self.values["endpoint-display-name"]
        model_id = self.values["endpoint-model-id"]
        if not model_id:
            raise ValueError("Provider model ID is required")
        context_window = positive_int(self.values["endpoint-context-window"], "Context window")
        value = self.values["endpoint-max-output"]
        max_output_tokens = positive_int(value, "Max output tokens") if value else None
        ContextBudget(context_window=context_window, max_output_tokens=max_output_tokens)
        request_options = json_object(self.values["endpoint-request-options"], "Request options")
        reasoning = _reasoning_config(self.values["endpoint-reasoning-config"])
        try:
            field = self.values["endpoint-reasoning-field"] or None
            if field not in (None, "reasoning_content", "reasoning"):
                raise ValueError("History reasoning field must be reasoning_content or reasoning")
            validate_reasoning_protocol_compatibility(self._provider.protocol, reasoning, field)
            reasoning.validate_request_options(
                {**self._provider.provider_options, **request_options}
            )
        except ValueError as exc:
            raise ValueError(f"Reasoning config is incompatible: {exc}") from exc
        validate_media_protocol_compatibility(
            self._provider.protocol,
            supports_image_input=self.toggles["endpoint-image-input"],
            supports_audio_input=self.toggles["endpoint-audio-input"],
            supports_video_input=self.toggles["endpoint-video-input"],
        )
        return TuiEndpointConfiguration(
            display_name=display_name or None,
            model_id=model_id,
            context_window=context_window,
            max_output_tokens=max_output_tokens,
            reasoning_text_field=cast(Literal["reasoning_content", "reasoning"] | None, field),
            reasoning=(
                None
                if self._existing is not None and reasoning == self._existing.reasoning
                else reasoning
            ),
            request_options=(
                None
                if self._existing is not None and request_options == self._existing.request_options
                else request_options
            ),
            **{
                field: self.toggles[choice_id]
                for choice_id, (field, _) in self._CAPABILITIES.items()
            },
        )

    def fields(self) -> Iterable[FieldSpec | Choice]:
        yield from _service_notice_choices(self._provider.notice)
        yield FieldSpec("endpoint-model-id", "Model ID", "BASIC", empty="Required")
        yield FieldSpec(
            "endpoint-context-window",
            "Context window",
            "BASIC",
            trailing=f"{self.values['endpoint-context-window']} tokens",
        )
        yield FieldSpec("endpoint-max-output", "Max output tokens", "BASIC", empty="Optional")
        yield FieldSpec("endpoint-display-name", "Display name", "BASIC", empty="Optional")
        for key, (_, label) in self._CAPABILITIES.items():
            yield FieldSpec(key, label, "ADVANCED", "toggle")
        effort = _REASONING_EFFORT_PRESET_LABELS.get(
            self._reasoning_effort_preset_name() or "", "Custom"
        )
        yield Choice(
            "endpoint-reasoning-effort", "Thinking effort", trailing=effort, group="ADVANCED"
        )
        summary = self._reasoning_summary_label()
        yield Choice(
            "endpoint-reasoning-summary",
            "Thinking summary",
            trailing=summary,
            group="ADVANCED",
            disabled=summary == "Invalid settings",
        )
        yield FieldSpec(
            "endpoint-reasoning-config",
            "Thinking settings (JSON)",
            "ADVANCED",
            "json",
            placeholder="Enter a reasoning JSON object",
        )
        yield FieldSpec(
            "endpoint-reasoning-field",
            "History reasoning field",
            "ADVANCED",
            empty="None",
            visible_when=lambda _: self._provider.protocol == "openai-chat-completions",
            placeholder="reasoning_content, reasoning, or empty",
        )
        yield FieldSpec(
            "endpoint-request-options",
            "Request options",
            "ADVANCED",
            "json",
            trailing=json_summary(self.values["endpoint-request-options"]),
            placeholder="Enter a JSON object",
        )

    def _reasoning_summary_label(self) -> str:
        try:
            current = _reasoning_config(self.values["endpoint-reasoning-config"])
        except ValueError:
            return "Invalid settings"
        if not current.capability.supported_summaries:
            return "None"
        return ", ".join(SUMMARY_LABELS[value] for value in current.capability.supported_summaries)


def _reasoning_text(value: EndpointReasoningConfig) -> str:
    return json_text(dict(value.model_dump(mode="json", exclude_none=True)))


def _reasoning_config(raw: str) -> EndpointReasoningConfig:
    value = json_object(raw, "Settings (JSON)")
    try:
        return EndpointReasoningConfig.model_validate(value)
    except (ConfigError, ValueError) as exc:
        raise ValueError(f"Reasoning config is invalid: {exc}") from exc


def _reasoning_effort_description(raw: str, *, theme: TuiTheme = DEFAULT_TUI_THEME) -> str:
    try:
        return _reasoning_effort_capability_description(_reasoning_config(raw), theme=theme)
    except ValueError:
        return "Invalid settings"


def _reasoning_effort_capability_description(
    value: EndpointReasoningConfig, *, theme: TuiTheme = DEFAULT_TUI_THEME
) -> str:
    capability = value.capability
    if capability.activation == "unsupported":
        return "Unsupported"
    activation = "Always on" if capability.activation == "always_on" else "Toggle"
    effort_count = len(capability.supported_efforts)
    return (
        activation
        if not effort_count
        else theme.inline_separator.join((activation, f"{effort_count} efforts"))
    )
