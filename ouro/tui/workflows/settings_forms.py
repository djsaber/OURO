from collections.abc import Awaitable, Callable, Iterable
from typing import cast

from ouro.config.models import AvailableModel
from ouro.config.views import CompactionConfigView, ToolExecutionConfigView
from ouro.kernel.permissions import PermissionMode
from ouro.kernel.reasoning import ReasoningRequest
from ouro.kernel.session import DEFAULT_MODEL
from ouro.kernel.tool import ToolExecutionMode
from ouro.tui.runtime.models import (
    TuiCompactionConfiguration,
    TuiToolConfiguration,
    TuiToolExecutionConfiguration,
)
from ouro.tui.terminal.presentation import PERMISSION_LABELS, THINKING_LABELS, TOOL_APPROVAL_LABEL
from ouro.tui.terminal.theme import DEFAULT_TUI_THEME, TuiTheme, theme_for
from ouro.tui.ui.form import FieldSpec, FormScreen, SaveAction, positive_float, positive_int
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.ui.menu_list import matches_filter
from ouro.tui.ui.menu_parts import Choice
from ouro.tui.workflows.model_choices import _RUNTIME_MODEL, ModelSourceMenu


class CompactionConfigurationScreen(FormScreen):
    """Edit compaction policy through the shared grouped inline menu."""

    def __init__(
        self,
        config: CompactionConfigView,
        *,
        models: tuple[AvailableModel, ...],
        theme: TuiTheme = DEFAULT_TUI_THEME,
        system_default_model: AvailableModel | None = None,
    ) -> None:
        self._initial_tui_theme = theme
        self._system_default_model = system_default_model
        policy = config.policy
        configured_model = (
            DEFAULT_MODEL
            if config.model.use_default_model
            else f"{config.model.provider_id}/{config.model.endpoint_id}"
            if config.model.has_dedicated_endpoint
            else _RUNTIME_MODEL
        )
        self._model_menu = ModelSourceMenu(
            models,
            conversation=Choice(_RUNTIME_MODEL, "Conversation model", group="MODEL SOURCE"),
            theme=theme,
        )
        reasoning = _reasoning_value(config.model.reasoning)
        configured_capability = self._model(configured_model)
        reasoning_options = _compaction_reasoning_options(configured_capability)
        if reasoning not in reasoning_options:
            reasoning = "default"
        values = {
            "compaction-strategy": config.strategy_id,
            "compaction-fallback": config.fallback_strategy_id or _NO_FALLBACK,
            "compaction-trigger": str(policy["trigger_ratio"]),
            "compaction-target": str(policy["target_ratio"]),
            "compaction-model": configured_model,
            "compaction-temperature": _optional_text(config.model.temperature),
            "compaction-max-output": _optional_text(config.model.max_output_tokens),
            "compaction-reasoning": reasoning,
        }

        super().__init__(
            title="CONTEXT COMPACTION",
            values=values,
            toggles={"compaction-auto": bool(policy["auto_enabled"])},
            save=SaveAction("compaction-save"),
        )

    async def activate(self, key: str) -> None:
        if key == "compaction-model":
            selected = await self.pick(
                "COMPACTION MODEL",
                self._model_choices(),
                placeholder="Filter models…",
                initial_value=self.values[key],
            )
            if selected is not None:
                self.values[key] = selected
                options = _compaction_reasoning_options(self._model(selected))
                if self.values["compaction-reasoning"] not in options:
                    self.values["compaction-reasoning"] = "default"

    async def _save_field(self, field_id: str, value: str) -> tuple[Choice, ...] | None:
        if field_id == "compaction-max-output" and value.strip().casefold() == "auto":
            value = ""
        return await super()._save_field(field_id, value)

    def _model_choices(self) -> tuple[Choice, ...]:
        return self._model_menu.choices(
            self.values["compaction-model"],
            has_default=self._system_default_model is not None,
            theme=theme_for(self),
        )

    def draft(self) -> TuiCompactionConfiguration:
        strategy = self.values["compaction-strategy"]
        fallback = self.values["compaction-fallback"]
        model = self.values["compaction-model"]
        if model == DEFAULT_MODEL and self._system_default_model is None:
            raise ValueError("Choose an available model or set a default model first.")
        trigger = _ratio(self.values["compaction-trigger"], "Start at usage (0–1)")
        target = _ratio(self.values["compaction-target"], "Reduce to usage (0–1)")
        if target >= trigger:
            raise ValueError("Set 'Reduce to usage' lower than 'Start at usage'.")
        if fallback == strategy:
            raise ValueError("Choose a different fallback strategy or turn the fallback off.")
        max_output_tokens = _optional_positive_int(
            self.values["compaction-max-output"], "Max output tokens"
        )
        return TuiCompactionConfiguration(
            strategy_id=strategy,
            fallback_strategy_id=None if fallback == _NO_FALLBACK else fallback,
            auto_enabled=self.toggles["compaction-auto"],
            trigger_ratio=trigger,
            target_ratio=target,
            model_key=None if model == _RUNTIME_MODEL else model,
            temperature=(
                _optional_bounded_float(
                    self.values["compaction-temperature"], "Temperature", minimum=0.0, maximum=2.0
                )
            ),
            max_output_tokens=max_output_tokens,
            reasoning=_reasoning_request(self.values["compaction-reasoning"]),
        )

    def fields(self) -> Iterable[FieldSpec | Choice]:
        v = self.values
        for key, label in (
            ("compaction-strategy", "Compaction method"),
            ("compaction-fallback", "Backup method"),
        ):
            method = {_NO_FALLBACK: "None", "builtin.llm_summary": "Summarize older messages"}.get(
                v[key], v[key]
            )
            yield Choice(key, label, group="STRATEGY", trailing=method, disabled=True)
        yield FieldSpec("compaction-auto", "Automatic compaction", "STRATEGY", "toggle")
        yield FieldSpec(
            "compaction-trigger",
            "Start at usage (0–1)",
            "THRESHOLDS",
            empty="Required",
            placeholder="Enter a ratio from 0 to 1",
        )
        yield FieldSpec(
            "compaction-target",
            "Reduce to usage (0–1)",
            "THRESHOLDS",
            empty="Required",
            placeholder="Enter a ratio below the trigger",
        )
        key = v["compaction-model"]
        yield Choice(
            "compaction-model",
            "Compaction model",
            group="MODEL",
            trailing=self._model_menu.label(key),
        )
        yield FieldSpec(
            "compaction-temperature",
            "Temperature",
            "MODEL",
            empty="Endpoint default",
            placeholder="Leave blank to use the endpoint default",
        )
        yield FieldSpec(
            "compaction-max-output",
            "Max output tokens",
            "MODEL",
            empty="Auto",
            placeholder="Leave blank for automatic sizing",
        )
        model = self._model(key)
        disabled = model is not None and model.reasoning.activation == "unsupported"
        value = v["compaction-reasoning"]
        yield FieldSpec(
            "compaction-reasoning",
            "Thinking",
            "MODEL",
            "select",
            options=_compaction_reasoning_options(model),
            trailing="Unsupported"
            if disabled
            else ""
            if value in {"enabled", "disabled"}
            else THINKING_LABELS[value],
            enabled=False if value == "disabled" else None,
            disabled=disabled,
        )

    def _model(self, key: str) -> AvailableModel | None:
        if key == DEFAULT_MODEL:
            return self._system_default_model
        return self._model_menu.model(key)


def _reasoning_value(request: ReasoningRequest | None) -> str:
    if request is None:
        return "default"
    return request.effort or request.mode


def _reasoning_request(value: str) -> ReasoningRequest | None:
    try:
        return _REASONING_REQUESTS[value]
    except KeyError as exc:
        raise ValueError(f"Unsupported thinking option: {value}") from exc


def _compaction_reasoning_options(model: AvailableModel | None) -> tuple[str, ...]:
    if model is None:
        return tuple(THINKING_LABELS)
    if model.reasoning.activation == "unsupported":
        return ("default",)
    values = ["default", "enabled"]
    if model.reasoning.activation == "toggle":
        values.append("disabled")
    values.extend(model.reasoning.supported_efforts)
    return tuple(values)


_TOOL_PERMISSION_CHOICES: dict[str, PermissionMode | None] = {
    "default": None,
    "auto": "auto",
    "approval": "approval",
    "deny": "deny",
}


_TOOL_SOURCE_LABELS = {
    "builtin": "Built-in",
    "mcp": "MCP",
    "builtin_plugin": "Plugin",
    "user_plugin": "Plugin",
    "unavailable": "Unavailable",
}


_TOOL_SOURCE_ORDER = {"Unavailable": 0, "Built-in": 1, "MCP": 2, "Plugin": 3}


class ToolConfigurationScreen(FormScreen):
    """Manage tool execution and permissions in one grouped menu."""

    _MODES = ("sequential", "parallel")

    def __init__(
        self,
        config: ToolExecutionConfigView,
        *,
        tools: tuple[TuiToolConfiguration, ...],
        on_permission: Callable[
            [str, PermissionMode | None], Awaitable[tuple[TuiToolConfiguration, ...] | None]
        ],
    ) -> None:
        self._tools = {tool.name: tool for tool in tools}
        self._on_permission = on_permission
        self._routes = {t.identity or t.name: t for t in tools if t.available}
        self._initial_routes = {
            key: (
                "inherit"
                if key not in config.ptc.tools
                else "ptc"
                if config.ptc.tools[key]
                else "native"
            )
            for key in sorted(self._routes.keys() | config.ptc.tools.keys())
        }
        values = {
            "tool-execution-mode": config.mode,
            "tool-max-concurrency": str(config.max_concurrency),
            "tool-max-output": str(config.max_output_chars),
            **{f"ptc:{key}": value for key, value in self._initial_routes.items()},
        }

        super().__init__(
            title="TOOL",
            toggles={"ptc-enabled": config.ptc.enabled},
            placeholder="Filter tools…",
            values=values,
            save=SaveAction("tool-config-save"),
        )
        self._list.matches = self._matches_filter

    def _matches_filter(self, choice: Choice, normalized_needle: str) -> bool:
        if choice.value.startswith("tool-source:"):
            source = choice.value.removeprefix("tool-source:")
            return any(
                self._matches_filter(row, normalized_needle)
                for row in self._choices
                if row.value.startswith("permission:")
                and _TOOL_SOURCE_LABELS[self._tools[row.value.removeprefix("permission:")].source]
                == source
            )
        if choice.value.startswith("permission:"):
            tool = self._tools.get(choice.value.removeprefix("permission:"))
            if (
                tool is not None
                and normalized_needle in _TOOL_SOURCE_LABELS[tool.source].casefold()
            ):
                return True
        return matches_filter(choice, normalized_needle)

    async def activate(self, selected: str) -> None:
        name = selected.removeprefix("permission:")
        tool = self._tools[name]
        if tool.permission_control == "tool":
            return
        current_permission = tool.permission_override or "default"
        theme = theme_for(self)

        async def save_permission(value: str) -> tuple[Choice, ...] | None:
            tools = await self._on_permission(name, _TOOL_PERMISSION_CHOICES[value])
            if tools is not None:
                self._tools = {tool.name: tool for tool in tools}
                self.update_choices(self.rows(), preferred_value=selected)
                if permissions.is_mounted and self.app.screen is permissions:
                    permissions.dismiss(None)
            return None

        permissions = ChoiceScreen(
            title=f"{TOOL_APPROVAL_LABEL.upper()}{theme.inline_separator}{tool.display_name}",
            placeholder=None,
            choices=_tool_permission_choices(
                current_permission, default_permission=tool.inherited_permission, theme=theme
            ),
            initial_value=current_permission,
            on_select=save_permission,
        )
        await self.open_child(permissions)
        return

    def draft(self) -> TuiToolExecutionConfiguration:
        return TuiToolExecutionConfiguration(
            mode=cast(ToolExecutionMode, self.values["tool-execution-mode"]),
            max_concurrency=positive_int(
                self.values["tool-max-concurrency"], "Parallel tool limit"
            ),
            max_output_chars=positive_int(self.values["tool-max-output"], "Max output characters"),
            ptc_enabled=self.toggles["ptc-enabled"],
            ptc_tools={
                key: {"inherit": None, "ptc": True, "native": False}[route]
                for key, old in self._initial_routes.items()
                if (route := self.values[f"ptc:{key}"]) != old
            },
        )

    def fields(self) -> Iterable[FieldSpec | Choice]:
        sequential = self.values["tool-execution-mode"] == "sequential"
        yield FieldSpec(
            "tool-execution-mode",
            "Run tools",
            "EXECUTION",
            "select",
            options=self._MODES,
            trailing="One at a time" if sequential else "In parallel",
        )
        for key, label in (
            ("tool-max-concurrency", "Parallel tool limit"),
            ("tool-max-output", "Max output characters"),
        ):
            yield FieldSpec(
                key, label, "EXECUTION", empty="Required", placeholder="Enter a positive integer"
            )
        yield FieldSpec("ptc-enabled", "Programmatic tool calling", "EXECUTION", "toggle")
        yield from _tool_choices(tuple(self._tools.values()))
        if self.toggles["ptc-enabled"]:
            for key in self._initial_routes:
                tool = self._routes.get(key)
                default = ("PTC" if tool.ptc_by_default else "Native") if tool else "offline"
                route = self.values[f"ptc:{key}"]
                yield FieldSpec(
                    f"ptc:{key}",
                    tool.display_name if tool else key,
                    "PTC ROUTING",
                    "select",
                    options=("inherit", "ptc", "native"),
                    description=key,
                    trailing=f"Inherit ({default})"
                    if route == "inherit"
                    else "PTC"
                    if route == "ptc"
                    else "Native",
                )


def _tool_choices(tools: tuple[TuiToolConfiguration, ...]) -> tuple[Choice, ...]:
    ordered = sorted(
        tools,
        key=lambda tool: (
            _TOOL_SOURCE_ORDER[_TOOL_SOURCE_LABELS[tool.source]],
            (tool.plugin_name or tool.plugin_id or "").casefold(),
            (tool.plugin_id or "").casefold(),
            tool.display_name.casefold(),
            tool.name.casefold(),
        ),
    )
    choices: list[Choice] = []
    previous_source = None
    for tool in ordered:
        source = _TOOL_SOURCE_LABELS[tool.source]
        if source != previous_source and source != "Unavailable":
            choices.append(
                Choice(f"tool-source:{source}", f"\n{source}", group="PERMISSIONS", disabled=True)
            )
        previous_source = source
        plugin_name = tool.plugin_name or tool.plugin_id
        label = tool.display_name
        if source == "Plugin" and plugin_name:
            label = f"{plugin_name}: {label}"
        elif source == "Unavailable":
            label = f"{source}: {label}"
        choices.append(
            Choice(
                f"permission:{tool.name}",
                label,
                group="PERMISSIONS",
                trailing=PERMISSION_LABELS[
                    (tool.effective_permission if tool.available else None) or "unavailable"
                ],
                disabled=tool.permission_control == "tool",
            )
        )
    return tuple(choices)


def _tool_permission_choices(
    current: str, *, default_permission: PermissionMode | None, theme: TuiTheme = DEFAULT_TUI_THEME
) -> tuple[Choice, ...]:
    return tuple(
        Choice(
            value,
            PERMISSION_LABELS[value],
            trailing=(
                PERMISSION_LABELS[default_permission]
                if value == "default" and default_permission is not None
                else ""
            ),
            marker=theme.selected_choice_marker if value == current else "",
        )
        for value in _TOOL_PERMISSION_CHOICES
    )


_NO_FALLBACK = "__ouro_no_fallback__"


_REASONING_REQUESTS: dict[str, ReasoningRequest | None] = {
    "default": None,
    "enabled": ReasoningRequest(mode="enabled"),
    "disabled": ReasoningRequest(mode="disabled"),
    "minimal": ReasoningRequest(mode="enabled", effort="minimal"),
    "low": ReasoningRequest(mode="enabled", effort="low"),
    "medium": ReasoningRequest(mode="enabled", effort="medium"),
    "high": ReasoningRequest(mode="enabled", effort="high"),
    "xhigh": ReasoningRequest(mode="enabled", effort="xhigh"),
    "max": ReasoningRequest(mode="enabled", effort="max"),
}


def _optional_positive_int(raw: str, label: str) -> int | None:
    return positive_int(raw, label) if raw.strip() else None


def _ratio(raw: str, label: str) -> float:
    value = positive_float(raw, label)
    if value > 1:
        raise ValueError(f"{label} must not exceed 1")
    return value


def _optional_bounded_float(
    raw: str, label: str, *, minimum: float, maximum: float
) -> float | None:
    if not raw.strip():
        return None
    try:
        value = float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{label} must be a number") from exc
    if not minimum <= value <= maximum:
        raise ValueError(f"{label} must be between {minimum:g} and {maximum:g}")
    return value


def _optional_text(value: object | None) -> str:
    return "" if value is None else str(value)
