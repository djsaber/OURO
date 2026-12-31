from collections.abc import Awaitable, Callable, Iterable
from typing import Literal

from ouro.config.compaction import CompactionConfig, CompactionModelConfig
from ouro.config.models import AvailableModel
from ouro.config.permissions import DEFAULT_REVIEWER_ID
from ouro.config.runtime import ToolExecutionUpdate
from ouro.config.tool_execution import ToolExecutionConfig
from ouro.kernel.context import BUILTIN_SUMMARY_STRATEGY, CompactionPolicy
from ouro.kernel.permissions import ToolPolicyEntry, ToolPolicyOverride
from ouro.kernel.reasoning import ReasoningRequest
from ouro.kernel.session import DEFAULT_MODEL
from ouro.tui.runtime.models import (
    ToolApprovalCatalog,
)
from ouro.tui.terminal.presentation import (
    PERMISSION_LABELS,
    THINKING_LABELS,
    TOOL_EFFECT_LABELS,
    TOOL_POLICY_DESCRIPTIONS,
    default_policy_description,
)
from ouro.tui.terminal.theme import DEFAULT_TUI_THEME, TuiTheme, theme_for
from ouro.tui.ui.editors import EditableChoiceScreen
from ouro.tui.ui.form import FieldSpec, FormScreen, SaveAction, positive_float, positive_int
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.ui.menu_parts import Choice
from ouro.tui.workflows.model_choices import (
    REASONING_REQUESTS,
    RUNTIME_MODEL,
    ModelSourceMenu,
    reasoning_value,
)


class CompactionConfigurationScreen(FormScreen[CompactionConfig]):
    """Edit compaction policy through the shared grouped inline menu."""

    def __init__(
        self,
        config: CompactionConfig,
        *,
        models: tuple[AvailableModel, ...],
        on_auto: Callable[[bool], Awaitable[None]],
        theme: TuiTheme = DEFAULT_TUI_THEME,
        system_default_model: AvailableModel | None = None,
    ) -> None:
        self._initial_tui_theme = theme
        self._on_auto = on_auto
        self._system_default_model = system_default_model
        policy = config.policy
        configured_model = (
            DEFAULT_MODEL
            if config.model.use_default_model
            else f"{config.model.provider_id}/{config.model.endpoint_id}"
            if config.model.has_dedicated_endpoint
            else RUNTIME_MODEL
        )
        self._model_menu = ModelSourceMenu(
            models,
            conversation=Choice(RUNTIME_MODEL, "Conversation model", group="MODEL SOURCE"),
            theme=theme,
        )
        reasoning = reasoning_value(config.model.reasoning)
        configured_capability = self._model(configured_model)
        reasoning_options = _compaction_reasoning_options(configured_capability)
        if reasoning not in reasoning_options:
            reasoning = "default"
        values = {
            "compaction-strategy": config.strategy_id,
            "compaction-fallback": config.fallback_strategy_id or _NO_FALLBACK,
            "compaction-trigger": str(policy.trigger_ratio),
            "compaction-target": str(policy.target_ratio),
            "compaction-model": configured_model,
            "compaction-temperature": _optional_text(config.model.temperature),
            "compaction-max-output": _optional_text(config.model.max_output_tokens),
            "compaction-reasoning": reasoning,
        }

        super().__init__(
            title="CONTEXT COMPACTION",
            values=values,
            toggles={"compaction-auto": bool(policy.auto_enabled)},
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

    def draft(self) -> CompactionConfig:
        strategy = self.values["compaction-strategy"]
        fallback = self.values["compaction-fallback"]
        model = self.values["compaction-model"]
        if model == DEFAULT_MODEL and self._system_default_model is None:
            raise ValueError("Choose an available model or set a default model first.")
        trigger = _ratio(self.values["compaction-trigger"], "Start at (0–1)")
        target = _ratio(self.values["compaction-target"], "Reduce to (0–1)")
        if target >= trigger:
            raise ValueError("Set 'Reduce to' lower than 'Start at'.")
        if fallback == strategy:
            raise ValueError("Choose a different fallback strategy or turn the fallback off.")
        max_output_tokens = _optional_positive_int(
            self.values["compaction-max-output"], "Max output tokens"
        )
        provider, _, endpoint = (
            model.partition("/") if model not in (DEFAULT_MODEL, RUNTIME_MODEL) else ("", "", "")
        )
        return CompactionConfig(
            strategy_id=strategy,
            fallback_strategy_id=None if fallback == _NO_FALLBACK else fallback,
            policy=CompactionPolicy(
                auto_enabled=self.toggles["compaction-auto"],
                trigger_ratio=trigger,
                target_ratio=target,
            ),
            model=CompactionModelConfig(
                provider_id=provider or None,
                endpoint_id=endpoint or None,
                use_default_model=model == DEFAULT_MODEL,
                temperature=(
                    _optional_bounded_float(
                        self.values["compaction-temperature"],
                        "Temperature",
                        minimum=0.0,
                        maximum=2.0,
                    )
                ),
                max_output_tokens=max_output_tokens,
                reasoning=_reasoning_request(self.values["compaction-reasoning"]),
            ),
        )

    def fields(self) -> Iterable[FieldSpec | Choice]:
        v = self.values
        for key, label in (
            ("compaction-strategy", "Method"),
            ("compaction-fallback", "Backup method"),
        ):
            method = {
                _NO_FALLBACK: "None",
                BUILTIN_SUMMARY_STRATEGY: "Summarize older messages",
            }.get(v[key], v[key])
            yield Choice(key, label, group="STRATEGY", trailing=method, disabled=True)
        yield FieldSpec(
            "compaction-auto",
            "Auto-compact",
            "STRATEGY",
            "toggle",
            on_toggle=self._on_auto,
        )
        yield FieldSpec(
            "compaction-trigger",
            "Start at (0–1)",
            "THRESHOLDS",
            empty="Required",
            placeholder="Enter a ratio from 0 to 1",
        )
        yield FieldSpec(
            "compaction-target",
            "Reduce to (0–1)",
            "THRESHOLDS",
            empty="Required",
            placeholder="Enter a ratio below the trigger",
        )
        key = v["compaction-model"]
        yield Choice(
            "compaction-model",
            "Model",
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
        yield FieldSpec(
            "compaction-reasoning",
            "Thinking",
            "MODEL",
            "select",
            options=tuple(
                Choice(value, THINKING_LABELS[value])
                for value in _compaction_reasoning_options(model)
            ),
            trailing="Unsupported" if disabled else None,
            disabled=disabled,
        )

    def _model(self, key: str) -> AvailableModel | None:
        if key == DEFAULT_MODEL:
            return self._system_default_model
        return self._model_menu.model(key)


def _reasoning_request(value: str) -> ReasoningRequest | None:
    if value == "default":
        return None
    try:
        return REASONING_REQUESTS[value]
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


class ToolConfigurationScreen(FormScreen[ToolExecutionUpdate]):
    """Edit shared limits and open the execution and approval menus."""

    def __init__(
        self,
        config: ToolExecutionConfig,
        *,
        on_update: Callable[[ToolExecutionUpdate], Awaitable[ToolExecutionConfig]],
        on_open: Callable[[str], Awaitable[None]],
    ) -> None:
        self._save_settings = on_update
        self._on_open = on_open
        super().__init__(
            title="TOOL",
            toggles={"tool-execution-mode": config.mode == "parallel"},
            values={
                "tool-max-concurrency": str(config.max_concurrency),
                "tool-max-output": str(config.max_output_chars),
            },
            save=SaveAction("tool-config-save", hint="Limits"),
        )

    async def activate(self, key: str) -> None:
        await self._on_open(key)

    def draft(self) -> ToolExecutionUpdate:
        return ToolExecutionUpdate(
            max_concurrency=positive_int(self.values["tool-max-concurrency"], "Max at once"),
            max_output_chars=positive_int(self.values["tool-max-output"], "Output limit"),
        )

    def fields(self) -> Iterable[FieldSpec | Choice]:
        yield FieldSpec(
            "tool-execution-mode",
            "Run together",
            "GENERAL",
            "toggle",
            on_toggle=lambda parallel: self._save_settings(
                ToolExecutionUpdate(mode="parallel" if parallel else "sequential")
            ),
        )
        for key, label, unit in (
            ("tool-max-concurrency", "Max at once", "tool"),
            ("tool-max-output", "Output limit", "character"),
        ):
            value = self.values[key]
            try:
                count = int(value)
                trailing = f"{count:,} {unit}{'' if count == 1 else 's'}"
            except ValueError:
                trailing = value or "Required"
            yield FieldSpec(
                key, label, "GENERAL", trailing=trailing, placeholder="Enter a positive integer"
            )
        yield Choice("execution", "Execution", group="MODES")
        yield Choice("approval", "Approval", group="MODES")


_PTC_MODES: dict[str, bool | None] = {"default": None, "ptc": True, "native": False}


def _route_label(ptc: bool | None) -> str:
    if ptc is None:
        return "default"
    return "ptc" if ptc else "native"


class ToolExecutionScreen(ChoiceScreen):
    """Switch tool calling modes and configure per-tool PTC routes."""

    def __init__(
        self,
        config: ToolExecutionConfig,
        *,
        tools: tuple[ToolPolicyEntry, ...],
        on_update: Callable[[ToolExecutionUpdate], Awaitable[ToolExecutionConfig]],
    ) -> None:
        self._save_settings = on_update
        self._tools = {t.identity or t.name: t for t in tools if t.available}
        self._ptc = config.ptc
        super().__init__(
            title="EXECUTION",
            description=(
                "In native mode, the agent calls tools directly. "
                "In ptc mode, it can run code to call selected tools."
            ),
            placeholder="Filter tools…",
            choices=self._routes(),
            on_select=self._select_mode,
            on_refresh=self._refresh_routes,
        )

    async def _refresh_routes(self) -> tuple[Choice, ...]:
        return self._routes()

    def _routes(self) -> tuple[Choice, ...]:
        choices = [
            Choice("ptc-enabled", "Execution mode", trailing_badge=_route_label(self._ptc.enabled))
        ]
        if self._ptc.enabled:
            overrides = self._ptc.tools
            for key in sorted(self._tools.keys() | overrides.keys()):
                tool = self._tools.get(key)
                ptc = overrides.get(key, tool.ptc_by_default) if tool else overrides[key]
                choices.append(
                    Choice(
                        f"ptc:{key}",
                        tool.display_name if tool else key,
                        group="PTC ROUTING",
                        description=key,
                        trailing=_route_label(ptc),
                    )
                )
        return tuple(choices)

    async def _save_mode(self, update: ToolExecutionUpdate) -> bool:
        try:
            self._ptc = (await self._save_settings(update)).ptc
        except Exception as exc:
            self.notify(str(exc), title="Could not save tool mode", severity="error", markup=False)
            return False
        return True

    async def _select_mode(self, key: str) -> None:
        if key == "ptc-enabled":
            await self._save_mode(ToolExecutionUpdate(ptc_enabled=not self._ptc.enabled))
            return

        identity = key.removeprefix("ptc:")
        tool = self._tools.get(identity)
        name = tool.display_name if tool else identity
        theme = theme_for(self)
        current = _route_label(self._ptc.tools.get(identity))

        async def save_route(value: str) -> bool:
            return await self._save_mode(
                ToolExecutionUpdate(ptc_tools={identity: _PTC_MODES[value]})
            )

        self.push_picker(
            f"EXECUTION{theme.inline_separator}{name}",
            tool_mode_choices(
                _PTC_MODES, default=_route_label(tool.ptc_by_default) if tool else ""
            ),
            current=current,
            save=save_route,
        )


TOOL_PERMISSION_CHOICES: dict[str, ToolPolicyOverride | None] = {
    "default": None,
    "allow": "allow",
    "ask": "ask",
    "deny": "deny",
}

REVIEWER_ID_KEY = "__ouro_reviewer_id__"
REVIEWER_TIMEOUT_KEY = "__ouro_reviewer_timeout__"
_PLUGIN_POLICY_PREFIX = "__ouro_plugin_policy__:"
_MCP_POLICY_PREFIX = "__ouro_mcp_policy__:"
_MAX_REVIEWER_TIMEOUT_SECONDS = 300.0


class ToolApprovalScreen(EditableChoiceScreen):
    """Manage review-mode reviewer settings, tool overrides, and plugin/MCP defaults."""

    DEFAULT_HINT = ChoiceScreen.DEFAULT_HINT
    BACK_HINT = ChoiceScreen.BACK_HINT

    def __init__(
        self,
        catalog: ToolApprovalCatalog,
        *,
        on_reload: Callable[[], Awaitable[ToolApprovalCatalog | None]],
        on_set_reviewer: Callable[[str | None, float | None], Awaitable[object]],
        on_set_plugin: Callable[[str, ToolPolicyOverride | None], Awaitable[object]],
        on_set_mcp_server: Callable[[str, ToolPolicyOverride | None], Awaitable[object]],
        on_set_tool: Callable[[ToolPolicyEntry, ToolPolicyOverride | None], Awaitable[object]],
        theme: TuiTheme = DEFAULT_TUI_THEME,
    ) -> None:
        self._initial_tui_theme = theme
        self._catalog = catalog
        self._tools = {tool.name: tool for tool in catalog.tools}
        self._reload_catalog = on_reload
        self._set_reviewer = on_set_reviewer
        self._set_plugin = on_set_plugin
        self._set_mcp_server = on_set_mcp_server
        self._set_tool = on_set_tool
        super().__init__(
            title="APPROVAL",
            description=(
                "Reviewer applies in review mode. Tool, plugin, and MCP server policy overrides "
                'apply across modes; "deny" always applies.'
            ),
            placeholder="Filter approval settings…",
            choices=approval_setting_choices(catalog, theme=theme),
            on_save=self._save_timeout,
            on_refresh=self._refresh_choices,
        )

    async def _refresh_choices(self) -> tuple[Choice, ...] | None:
        reloaded = await self._reload_catalog()
        if reloaded is None:
            return None
        self._catalog = reloaded
        self._tools = {tool.name: tool for tool in reloaded.tools}
        return approval_setting_choices(reloaded, theme=theme_for(self))

    async def _select_choice(self, selected: str) -> None:
        if self._page_stack:
            await ChoiceScreen._select_choice(self, selected)
            return
        if self._editing_value is not None or selected == REVIEWER_TIMEOUT_KEY:
            await super()._select_choice(selected)
            return
        await self._open_picker(selected)

    async def _commit(self, title: str, operation: Callable[[], Awaitable[object]]) -> bool:
        try:
            await operation()
        except Exception as exc:  # noqa: BLE001 - validation and write failures are user-visible.
            self.notify(str(exc), title=title, severity="error", markup=False)
            return False
        return True

    async def _save_timeout(self, _key: str, raw: str) -> tuple[Choice, ...] | None:
        async def save() -> None:
            seconds = positive_float(raw, "Reviewer timeout")
            if seconds > _MAX_REVIEWER_TIMEOUT_SECONDS:
                raise ValueError(
                    f"Reviewer timeout must not exceed {_MAX_REVIEWER_TIMEOUT_SECONDS:g} seconds"
                )
            await self._set_reviewer(None, seconds)

        if not await self._commit("Could not change reviewer timeout", save):
            return None
        return await self._refresh_choices()

    async def _open_picker(self, selected: str) -> None:
        theme = theme_for(self)
        if selected == REVIEWER_ID_KEY:
            current = self._catalog.permissions.reviewer_id
            self.push_picker(
                f"APPROVAL{theme.inline_separator}REVIEWER",
                _reviewer_choices(self._catalog.reviewers, current=current),
                current=current,
                save=lambda value: self._commit(
                    "Could not change approval reviewer", lambda: self._set_reviewer(value, None)
                ),
            )
            return

        if selected.startswith(_PLUGIN_POLICY_PREFIX):
            plugin_id = selected.removeprefix(_PLUGIN_POLICY_PREFIX)
            plugin = next((item for item in self._catalog.plugins if item.name == plugin_id), None)
            display_name = plugin.display_name if plugin is not None else plugin_id
            self.push_picker(
                f"APPROVAL{theme.inline_separator}{display_name}",
                tool_permission_choices(),
                current=self._catalog.permissions.plugins.get(plugin_id) or "default",
                save=lambda value: self._commit(
                    "Could not change plugin policy",
                    lambda: self._set_plugin(plugin_id, TOOL_PERMISSION_CHOICES[value]),
                ),
            )
            return

        if selected.startswith(_MCP_POLICY_PREFIX):
            server_id = selected.removeprefix(_MCP_POLICY_PREFIX)
            server = next(
                (item for item in self._catalog.mcp_servers if item.server_id == server_id),
                None,
            )
            display_name = server.name if server is not None else server_id
            self.push_picker(
                f"APPROVAL{theme.inline_separator}{display_name}",
                tool_permission_choices(),
                current=(server.policy if server is not None else None) or "default",
                save=lambda value: self._commit(
                    "Could not change MCP server policy",
                    lambda: self._set_mcp_server(server_id, TOOL_PERMISSION_CHOICES[value]),
                ),
            )
            return

        tool = self._tools[selected]
        self.push_picker(
            f"APPROVAL{theme.inline_separator}{tool.display_name}",
            tool_permission_choices(
                effect=tool.effect if tool.available else None,
                inherited_policy=tool.inherited_policy,
                inherited_source=tool.inherited_source,
            ),
            current=tool.policy_override or "default",
            save=lambda value: self._commit(
                "Could not change tool policy",
                lambda: self._set_tool(tool, TOOL_PERMISSION_CHOICES[value]),
            ),
        )


def tool_permission_choices(
    *,
    effect: str | None = None,
    inherited_policy: str | None = None,
    inherited_source: Literal["plugin", "mcp"] | None = None,
) -> tuple[Choice, ...]:
    scope = "MCP server" if inherited_source == "mcp" else "plugin"
    return (
        Choice(
            "default",
            "default",
            trailing=default_policy_description(
                effect=effect,
                inherited_policy=inherited_policy,
                inherited_source=inherited_source,
            ),
        ),
        *(
            Choice(
                mode,
                mode,
                trailing=(
                    f"Blocked by {scope} deny in all modes"
                    if inherited_policy == "deny" and mode != "deny"
                    else TOOL_POLICY_DESCRIPTIONS[mode]
                ),
            )
            for mode in ("allow", "ask", "deny")
        ),
    )


def _reviewer_choices(available: tuple[str, ...], *, current: str) -> tuple[Choice, ...]:
    ordered = sorted(
        dict.fromkeys((*available, current)),
        key=lambda item: (item != DEFAULT_REVIEWER_ID, item not in available, item.casefold()),
    )
    return tuple(
        Choice(
            reviewer_id,
            reviewer_id,
            trailing=(
                "Built-in rules"
                if reviewer_id == DEFAULT_REVIEWER_ID and reviewer_id in available
                else "unavailable"
                if reviewer_id not in available
                else ""
            ),
        )
        for reviewer_id in ordered
    )


def approval_setting_choices(
    catalog: ToolApprovalCatalog, *, theme: TuiTheme = DEFAULT_TUI_THEME
) -> tuple[Choice, ...]:
    permissions = catalog.permissions
    timeout_text = f"{permissions.reviewer_timeout_seconds:g}"
    review_choices = (
        Choice(
            REVIEWER_ID_KEY,
            "Approval reviewer",
            group="Review",
            trailing=permissions.reviewer_id,
            trailing_badge="" if permissions.reviewer_id in catalog.reviewers else "Unavailable",
            search_alias="reviewer\nreview mode",
        ),
        Choice(
            REVIEWER_TIMEOUT_KEY,
            "Reviewer timeout",
            group="Review",
            trailing=f"{timeout_text} seconds",
            edit_value=timeout_text,
            edit_placeholder="Enter seconds (0 < value <= 300)",
            search_alias="timeout\nreview mode",
        ),
    )
    installed = {plugin.name: plugin for plugin in catalog.plugins}
    tool_owners = {tool.owner_id for tool in catalog.tools if tool.available and tool.owner_id}
    plugin_ids = (
        tool_owners
        | set(permissions.plugins)
        | {
            plugin.name
            for plugin in catalog.plugins
            if not plugin.builtin or bool(plugin.contributions.get("tools"))
        }
    )
    plugin_choices = tuple(
        Choice(
            f"{_PLUGIN_POLICY_PREFIX}{plugin_id}",
            installed[plugin_id].display_name if plugin_id in installed else plugin_id,
            group="Plugins",
            trailing=PERMISSION_LABELS[permissions.plugins.get(plugin_id) or "default"],
            trailing_badge=""
            if plugin_id in installed or plugin_id in tool_owners
            else "Unavailable",
            search_alias=(
                plugin_id
                if plugin_id in installed and installed[plugin_id].display_name != plugin_id
                else ""
            ),
        )
        for plugin_id in sorted(
            plugin_ids,
            key=lambda pid: (
                (installed[pid].display_name if pid in installed else pid).casefold(),
                pid.casefold(),
            ),
        )
    )
    mcp_choices = tuple(
        Choice(
            f"{_MCP_POLICY_PREFIX}{server.server_id}",
            server.name,
            group="MCP Servers",
            trailing=PERMISSION_LABELS[server.policy or "default"],
            trailing_badge="" if server.enabled else "Disabled",
            enabled_state=server.enabled,
            search_alias=server.server_id if server.server_id != server.name else "",
        )
        for server in sorted(
            catalog.mcp_servers,
            key=lambda item: (item.name.casefold(), item.server_id),
        )
    )
    all_tool_choices = tool_approval_choices(catalog.tools, theme=theme)
    available_tools = tuple(choice for choice in all_tool_choices if choice.group != "Unavailable")
    unavailable_tools = tuple(
        choice for choice in all_tool_choices if choice.group == "Unavailable"
    )
    return (*review_choices, *available_tools, *plugin_choices, *mcp_choices, *unavailable_tools)


_TOOL_GROUP_ORDER = {
    "Built-in Tools": 0,
    "Plugin Tools": 1,
    "MCP Tools": 2,
    "Unavailable": 3,
}


def _tool_group(tool: ToolPolicyEntry) -> str:
    if tool.source == "unavailable":
        return "Unavailable"
    if tool.source == "builtin":
        return "Built-in Tools"
    if tool.is_user_mcp:
        return "MCP Tools"
    return "Plugin Tools"


def tool_approval_choices(
    tools: tuple[ToolPolicyEntry, ...], *, theme: TuiTheme = DEFAULT_TUI_THEME
) -> tuple[Choice, ...]:
    ordered = sorted(
        tools,
        key=lambda tool: (
            _TOOL_GROUP_ORDER[_tool_group(tool)],
            (tool.owner_id or "").casefold(),
            tool.display_name.casefold(),
            tool.name.casefold(),
        ),
    )
    choices: list[Choice] = []
    for tool in ordered:
        if tool.approval_exempt:
            continue
        group = _tool_group(tool)
        plugin_name = tool.owner_id
        label = tool.display_name
        if group == "Plugin Tools" and plugin_name:
            label = f"{plugin_name}: {label}"
        unmanaged_mcp = tool.is_user_mcp and not (tool.mcp_server_id and tool.mcp_tool_name)
        if unmanaged_mcp:
            trailing = PERMISSION_LABELS["unavailable"]
        elif not tool.available:
            saved = PERMISSION_LABELS[tool.policy_override or "default"]
            trailing = theme.inline_separator.join(("unavailable", saved))
        else:
            effect = TOOL_EFFECT_LABELS[tool.effect]
            policy = PERMISSION_LABELS[tool.effective_policy or "default"]
            trailing = theme.inline_separator.join((effect, policy))
        choices.append(
            Choice(
                tool.name,
                label,
                group=group,
                trailing=trailing,
                disabled=unmanaged_mcp,
            )
        )
    return tuple(choices)


def tool_mode_choices(modes: Iterable[str], *, default: str) -> tuple[Choice, ...]:
    return tuple(
        Choice(value, value, trailing=default if value == "default" else "") for value in modes
    )


_NO_FALLBACK = "__ouro_no_fallback__"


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
