from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import replace
from typing import Literal, cast

from ouro.config.agent_profiles import (
    AgentDefinitionDetail,
    AgentDefinitionView,
    AgentToolOptionView,
)
from ouro.config.models import AvailableModel
from ouro.config.views import AgentRuntimeConfigView, MCPServerConfigView, MCPTransportInput
from ouro.kernel.delegation import AgentProfileContent, ToolSelection
from ouro.kernel.permissions import SESSION_APPROVAL_MODES, ToolPolicyOverride
from ouro.kernel.session import DEFAULT_MODEL, ApprovalMode
from ouro.kernel.tool import ExternalToolEffect
from ouro.tui.runtime.models import (
    TuiAgentRuntimeConfiguration,
    TuiMCPServerConfiguration,
)
from ouro.tui.terminal.presentation import APPROVAL_MODE_LABELS, TOOL_APPROVAL_LABEL
from ouro.tui.terminal.theme import DEFAULT_TUI_THEME, TuiTheme, theme_for
from ouro.tui.ui.form import FieldSpec, FormScreen, SaveAction, integer, json_value, positive_float
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.ui.menu_parts import Choice
from ouro.tui.workflows.model_choices import (
    _RUNTIME_MODEL,
    ModelSourceMenu,
    approval_choices,
    model_choices,
)
from ouro.tui.workflows.settings_forms import tool_permission_choices


def agent_definition_status(definition: AgentDefinitionView, *, theme: TuiTheme) -> str:
    labels = []
    if definition.enabled and not definition.allowed_by_policy:
        labels.append("Restricted by policy")
    if definition.compatibility == "unavailable":
        labels.append("Tools unavailable")
    return theme.inline_separator.join(labels)


class AgentDispatchPolicyScreen(FormScreen[TuiAgentRuntimeConfiguration]):
    """Edit the global subagent dispatch ceiling through shared choice pages."""

    def __init__(
        self,
        config: AgentRuntimeConfigView,
        *,
        models: tuple[AvailableModel, ...],
        on_update: Callable[[TuiAgentRuntimeConfiguration], Awaitable[AgentRuntimeConfigView]],
        theme: TuiTheme = DEFAULT_TUI_THEME,
    ) -> None:
        self._initial_tui_theme = theme
        self._save_settings = on_update
        policy = config.spawn_policy
        self._models = models
        self._allowed_model_keys = {model.key for model in models if policy.allows_model(model.key)}
        self._initial_allowed_model_keys = frozenset(self._allowed_model_keys)
        toggles: dict[str, bool] = {
            "agent-policy-sync": "sync" in policy.allowed_execution_modes,
            "agent-policy-async": "async" in policy.allowed_execution_modes,
            "agent-policy-write": policy.allow_write,
            "agent-policy-mcp": policy.allow_mcp,
        }

        super().__init__(
            title="SUBAGENT PERMISSIONS",
            toggles=toggles,
            save=SaveAction("agent-policy-save", hint="Allowed models"),
        )

    def has_unsaved_changes(self) -> bool:
        return self._allowed_model_keys != self._initial_allowed_model_keys

    async def activate(self, key: str) -> None:
        async def toggle(model_key: str) -> tuple[Choice, ...] | None:
            self._allowed_model_keys.symmetric_difference_update({model_key})
            return self._model_choices()

        await self.open_child(
            ChoiceScreen(
                title="ALLOWED SUBAGENT MODELS",
                placeholder="Filter models…",
                choices=self._model_choices(),
                on_select=toggle,
                interaction_hint=ChoiceScreen.TOGGLE_HINT,
            )
        )

    def draft(self) -> TuiAgentRuntimeConfiguration:
        models_changed = self.has_unsaved_changes()
        if models_changed and not self._allowed_model_keys:
            raise ValueError("At least one allowed model is required")
        return TuiAgentRuntimeConfiguration(
            allowed_model_patterns=tuple(sorted(self._allowed_model_keys))
            if models_changed
            else None
        )

    def _model_choices(self) -> tuple[Choice, ...]:
        theme = theme_for(self)
        return tuple(
            replace(
                choice,
                marker=(
                    theme.selected_choice_marker if choice.value in self._allowed_model_keys else ""
                ),
            )
            for choice in model_choices(self._models, theme=theme)
        )

    def fields(self) -> Iterable[FieldSpec | Choice]:
        yield Choice(
            "agent-policy-models",
            "Allowed models",
            trailing=f"{len(self._allowed_model_keys)} of {len(self._models)}",
            group="MODELS",
            disabled=not self._models,
        )
        yield FieldSpec(
            "agent-policy-sync",
            "Wait for results",
            "EXECUTION",
            "toggle",
            on_toggle=lambda enabled: self._save_settings(
                TuiAgentRuntimeConfiguration(allowed_execution_modes={"sync": enabled})
            ),
        )
        yield FieldSpec(
            "agent-policy-async",
            "Run in background",
            "EXECUTION",
            "toggle",
            on_toggle=lambda enabled: self._save_settings(
                TuiAgentRuntimeConfiguration(allowed_execution_modes={"async": enabled})
            ),
        )
        yield Choice(
            "agent-policy-depth", "Nesting limit", trailing="1", group="EXECUTION", disabled=True
        )
        yield Choice(
            "agent-policy-lifecycle",
            "Task duration",
            trailing="Until parent task ends",
            group="EXECUTION",
            disabled=True,
        )
        yield FieldSpec(
            "agent-policy-write",
            "Allow writes",
            "CAPABILITIES",
            "toggle",
            on_toggle=lambda enabled: self._save_settings(
                TuiAgentRuntimeConfiguration(allow_write=enabled)
            ),
        )
        yield FieldSpec(
            "agent-policy-mcp",
            "Allow MCP tools",
            "CAPABILITIES",
            "toggle",
            on_toggle=lambda enabled: self._save_settings(
                TuiAgentRuntimeConfiguration(allow_mcp=enabled)
            ),
        )


class AgentDefinitionConfigurationScreen(FormScreen[AgentProfileContent]):
    """Create or edit one user AgentDefinition and its tool selection."""

    _TOOL_PREFIX = "agent-definition-tool:"

    def __init__(
        self,
        tools: tuple[AgentToolOptionView, ...],
        models: tuple[AvailableModel, ...],
        existing: AgentDefinitionDetail | None = None,
        *,
        theme: TuiTheme = DEFAULT_TUI_THEME,
        system_default_model: AvailableModel | None = None,
    ) -> None:
        self._initial_tui_theme = theme
        self._tools = {tool.name: tool for tool in tools}
        self._system_default_model = system_default_model
        configured_model = (
            existing.model
            if existing is not None and existing.model is not None
            else _RUNTIME_MODEL
        )
        self._model_menu = ModelSourceMenu(
            models,
            conversation=Choice(_RUNTIME_MODEL, "Conversation model", group="MODEL SOURCE"),
            theme=theme,
        )
        values = {
            "agent-definition-name": existing.name if existing is not None else "",
            "agent-definition-description": (existing.description if existing is not None else ""),
            "agent-definition-prompt": existing.system_prompt if existing is not None else "",
            "agent-definition-model": configured_model,
            "agent-definition-approval": (
                existing.approval_mode
                if existing is not None and existing.approval_mode is not None
                else "inherit"
            ),
            "agent-definition-unattended": (
                "inherit"
                if existing is None or existing.unattended is None
                else "on"
                if existing.unattended
                else "off"
            ),
        }
        selection = existing.tool_selection if existing is not None else ToolSelection()

        self._selected_tools = set(selection.names)
        self._initial_tools = frozenset(self._selected_tools)
        values["agent-definition-tool-mode"] = selection.mode
        super().__init__(
            title="EDIT SUBAGENT" if existing else "CREATE SUBAGENT",
            placeholder="Filter subagent settings or tools…",
            values=values,
            save=SaveAction("agent-definition-save"),
        )

    def has_unsaved_changes(self) -> bool:
        return super().has_unsaved_changes() or (
            self.values["agent-definition-tool-mode"] == "selected"
            and self._selected_tools != self._initial_tools
        )

    async def activate(self, key: str) -> None:
        if key.startswith(self._TOOL_PREFIX):
            self._selected_tools.symmetric_difference_update({key.removeprefix(self._TOOL_PREFIX)})
        elif key == "agent-definition-model":
            model = await self.pick(
                "SUBAGENT MODEL",
                self._model_choices(),
                placeholder="Filter models…",
                initial_value=self.values[key],
            )
            if model is not None:
                self.values[key] = model
        elif key == "agent-definition-approval":
            theme = theme_for(self)
            current = self.values[key]
            selected = await self.pick(
                "SUBAGENT APPROVAL",
                (
                    Choice(
                        "inherit",
                        "Inherit parent",
                        description=(
                            "Copy the parent session's approval mode when creating a subagent"
                        ),
                        marker=theme.selected_choice_marker if current == "inherit" else "",
                    ),
                    *approval_choices(SESSION_APPROVAL_MODES, selected=current, theme=theme),
                ),
                initial_value=current,
            )
            if selected is not None:
                self.values[key] = selected

    def draft(self) -> AgentProfileContent:
        if (
            self.values["agent-definition-model"] == DEFAULT_MODEL
            and self._system_default_model is None
        ):
            raise ValueError("Choose an available model or set a default model first.")
        required = (
            ("agent-definition-name", "Name"),
            ("agent-definition-description", "Description"),
        )
        for field, label in required:
            if not self.values[field].strip():
                raise ValueError(f"{label} is required")
        selection = ToolSelection(
            mode=cast(Literal["all", "selected"], self.values["agent-definition-tool-mode"]),
            names=(
                tuple(sorted(self._selected_tools))
                if self.values["agent-definition-tool-mode"] == "selected"
                else ()
            ),
        )
        raw_approval = self.values["agent-definition-approval"]
        approval_mode: ApprovalMode | None = (
            None if raw_approval == "inherit" else cast(ApprovalMode, raw_approval)
        )
        raw_unattended = self.values["agent-definition-unattended"]
        unattended: bool | None = None if raw_unattended == "inherit" else raw_unattended == "on"
        return AgentProfileContent(
            name=self.values["agent-definition-name"],
            description=self.values["agent-definition-description"],
            system_prompt=self.values["agent-definition-prompt"],
            tool_selection=selection,
            model=(
                None
                if self.values["agent-definition-model"] == _RUNTIME_MODEL
                else self.values["agent-definition-model"]
            ),
            approval_mode=approval_mode,
            unattended=unattended,
        )

    def fields(self) -> Iterable[FieldSpec | Choice]:
        yield FieldSpec(
            "agent-definition-name",
            "Name",
            "IDENTITY",
            empty="Required",
            placeholder="Enter a display name",
        )
        yield FieldSpec(
            "agent-definition-description",
            "Description",
            "INSTRUCTIONS",
            empty="Required",
            placeholder="Describe when this subagent should be used",
        )
        yield FieldSpec(
            "agent-definition-prompt",
            "Instructions",
            "INSTRUCTIONS",
            trailing=f"{len(self.values['agent-definition-prompt'])} characters",
            placeholder="Enter subagent-specific instructions",
        )
        yield Choice(
            "agent-definition-model",
            "Model",
            group="MODEL",
            trailing=self._model_menu.label(self.values["agent-definition-model"]),
        )
        raw_approval = self.values["agent-definition-approval"]
        yield Choice(
            "agent-definition-approval",
            TOOL_APPROVAL_LABEL,
            group="APPROVAL",
            group_trailing="Applies only when creating new subagent sessions",
            trailing=(
                "Inherit parent"
                if raw_approval == "inherit"
                else APPROVAL_MODE_LABELS.get(raw_approval, raw_approval)
            ),
        )
        yield FieldSpec(
            "agent-definition-unattended",
            "Unattended",
            "APPROVAL",
            "select",
            group_trailing="Applies only when creating new subagent sessions",
            options=(
                Choice("inherit", "Inherit parent"),
                Choice("on", "On"),
                Choice("off", "Off"),
            ),
        )
        all_tools = self.values["agent-definition-tool-mode"] == "all"
        yield FieldSpec(
            "agent-definition-tool-mode",
            "Tool access",
            "TOOLS",
            "select",
            options=(Choice("all", "All tools"), Choice("selected", "Selected tools")),
        )
        if not all_tools:
            theme = theme_for(self)
            for name in sorted(self._tools.keys() | self._selected_tools, key=str.casefold):
                tool = self._tools.get(name)
                yield Choice(
                    self._TOOL_PREFIX + name,
                    name,
                    group="SELECTED TOOLS",
                    trailing="Unavailable" if tool is None else tool.effect.replace("_", " "),
                    marker=theme.selected_choice_marker if name in self._selected_tools else "",
                )

    def _model_choices(self) -> tuple[Choice, ...]:
        return self._model_menu.choices(
            self.values["agent-definition-model"],
            has_default=self._system_default_model is not None,
            theme=theme_for(self),
        )


class MCPConfigurationScreen(FormScreen[TuiMCPServerConfiguration]):
    """Edit MCP settings through the shared grouped inline-edit menu."""

    def __init__(
        self, existing: MCPServerConfigView | None = None, *, theme: TuiTheme = DEFAULT_TUI_THEME
    ) -> None:
        self._initial_tui_theme = theme
        self._existing = existing
        transport = existing.transport if existing is not None else "stdio"
        values = {
            "mcp-name": existing.name if existing is not None else "",
            "mcp-transport": transport,
            "mcp-target": (
                (existing.command if transport == "stdio" else existing.url) or ""
                if existing is not None
                else ""
            ),
            "mcp-args": "",
            "mcp-cwd": existing.cwd or "" if existing is not None else "",
            "mcp-env": "",
            "mcp-inherit-env": "",
            "mcp-headers": "",
            "mcp-credential-refs": "",
            "mcp-policy": (
                existing.policy if existing is not None and existing.policy else "default"
            ),
            "mcp-tool-policies": "",
            "mcp-tool-effects": "",
            "mcp-reconnect-attempts": str(
                existing.max_reconnect_attempts if existing is not None else 3
            ),
            "mcp-reconnect-backoff": str(
                existing.reconnect_backoff_seconds if existing is not None else 0.5
            ),
            "mcp-timeout": str(existing.timeout_seconds if existing is not None else 30.0),
            "mcp-health-interval": str(
                existing.health_check_interval_seconds if existing is not None else 30.0
            ),
        }
        toggles = {
            "mcp-enabled": existing.enabled if existing is not None else True,
            "mcp-auto-start": existing.auto_start if existing is not None else False,
            "mcp-auto-reconnect": (existing.auto_reconnect if existing is not None else True),
            "mcp-trust-annotations": (
                existing.trust_annotations if existing is not None else False
            ),
        }

        super().__init__(
            title="EDIT MCP SERVER" if existing else "ADD MCP SERVER",
            values=values,
            toggles=toggles,
            save=SaveAction("mcp-save"),
        )

    def draft(self) -> TuiMCPServerConfiguration:
        name = self.values["mcp-name"]
        if not name:
            raise ValueError("Display name is required")
        transport = cast(MCPTransportInput, self.values["mcp-transport"])
        target = self.values["mcp-target"] or None
        if (self._existing is None or transport != self._existing.transport) and not target:
            raise ValueError(
                "Enter the command to start the server."
                if transport == "stdio"
                else "Enter the server URL."
            )
        tool_policies = _optional_json_mapping(self.values["mcp-tool-policies"], "Tool policies")
        if tool_policies is not None and any(
            value not in {"allow", "ask", "deny"} for value in tool_policies.values()
        ):
            raise ValueError("Tool policies must be allow, ask, or deny")
        effects = _optional_json_mapping(self.values["mcp-tool-effects"], "Tool effects")
        if any(
            not name.strip() for mapping in (tool_policies, effects) if mapping for name in mapping
        ):
            raise ValueError("Tool names must not be blank")
        if effects is not None and any(
            value not in {"read_only", "state_changing", "unknown"} for value in effects.values()
        ):
            raise ValueError("Tool effects must be read_only, state_changing, or unknown")
        raw_policy = self.values["mcp-policy"]
        policy: ToolPolicyOverride | None = (
            None if raw_policy == "default" else cast(ToolPolicyOverride, raw_policy)
        )
        return TuiMCPServerConfiguration(
            server_id=self._existing.server_id if self._existing is not None else None,
            name=name,
            transport=transport,
            target=target,
            args=_optional_json_string_list(self.values["mcp-args"], "Arguments"),
            env=_optional_json_mapping(self.values["mcp-env"], "Environment"),
            inherit_env=_optional_json_string_list(
                self.values["mcp-inherit-env"], "Inherit variables"
            ),
            cwd=self.values["mcp-cwd"] or None,
            headers=_optional_json_mapping(self.values["mcp-headers"], "Headers"),
            credential_refs=_optional_json_mapping(
                self.values["mcp-credential-refs"], "Credential references"
            ),
            enabled=self.toggles["mcp-enabled"],
            auto_start=self.toggles["mcp-auto-start"],
            auto_reconnect=self.toggles["mcp-auto-reconnect"],
            max_reconnect_attempts=_non_negative_int(
                self.values["mcp-reconnect-attempts"], "Reconnect attempts"
            ),
            reconnect_backoff_seconds=positive_float(
                self.values["mcp-reconnect-backoff"], "Retry delay"
            ),
            timeout_seconds=positive_float(self.values["mcp-timeout"], "Timeout"),
            health_check_interval_seconds=positive_float(
                self.values["mcp-health-interval"], "Check interval"
            ),
            policy=policy,
            tool_policy_overrides=(
                cast(dict[str, ToolPolicyOverride], tool_policies)
                if tool_policies is not None
                else None
            ),
            trust_annotations=self.toggles["mcp-trust-annotations"],
            tool_effect_overrides=(
                cast(dict[str, ExternalToolEffect], effects) if effects is not None else None
            ),
        )

    def fields(self) -> Iterable[FieldSpec | Choice]:
        v = self.values
        old = self._existing
        preserved = theme_for(self).inline_separator.join(("Configured", "preserved"))
        transport = v["mcp-transport"]
        local = transport == "stdio"
        yield FieldSpec(
            "mcp-name",
            "Display name",
            "DETAILS",
            empty="Required",
            placeholder="Enter a display name",
        )
        yield FieldSpec(
            "mcp-transport",
            "Connection type",
            "CONNECTION",
            "select",
            options=(
                Choice("stdio", "Local process"),
                Choice("http", "Remote (HTTP)"),
                Choice("sse", "Remote (SSE)"),
            ),
        )
        yield FieldSpec(
            "mcp-target",
            "Command" if local else "URL",
            "CONNECTION",
            empty="Required",
            placeholder="Enter the command only, e.g. npx" if local else "Enter the MCP URL",
        )
        yield FieldSpec(
            "mcp-args",
            "Arguments (JSON)",
            "PROCESS",
            "json",
            empty=preserved if old and old.args else "Default",
            placeholder='Enter a JSON array, e.g. ["-m", "server"]',
        )
        yield FieldSpec(
            "mcp-cwd",
            "Working directory",
            "PROCESS",
            empty="Default",
            placeholder="Enter a working directory or leave blank",
        )
        yield FieldSpec(
            "mcp-inherit-env",
            "Inherit variables (JSON)",
            "PROCESS",
            "json",
            empty=preserved if old and old.inherit_env else "Default",
            placeholder='Enter a JSON array, e.g. ["PATH"]',
        )
        for key, label, hint, saved in (
            (
                "mcp-env",
                "Environment (JSON)",
                'Enter a JSON object, e.g. {"KEY":"value"}',
                old and old.env,
            ),
            (
                "mcp-headers",
                "HTTP headers (JSON)",
                'Enter a JSON object, e.g. {"Authorization":"..."}',
                old and old.headers,
            ),
            (
                "mcp-credential-refs",
                "Credential references (JSON)",
                "Enter credential references as a JSON object",
                old and old.credential_refs,
            ),
        ):
            yield FieldSpec(
                key,
                label,
                "CREDENTIALS",
                "masked",
                placeholder=hint,
                trailing="Configured" if v[key] else preserved if saved else "Not set",
            )
        yield FieldSpec(
            "mcp-policy",
            TOOL_APPROVAL_LABEL,
            "TOOLS",
            "select",
            options=tool_permission_choices(),
        )
        yield FieldSpec("mcp-trust-annotations", "Trust read-only hints", "TOOLS", "toggle")
        yield FieldSpec(
            "mcp-tool-policies",
            "Tool policies (JSON)",
            "TOOLS",
            "json",
            empty=preserved if old and old.tool_policy_overrides else "Default",
            placeholder="Enter tool policies as a JSON object",
        )
        yield FieldSpec(
            "mcp-tool-effects",
            "Tool effects (JSON)",
            "TOOLS",
            "json",
            empty=preserved if old and old.tool_effect_overrides else "Default",
            placeholder="Enter tool effects as a JSON object",
        )
        group = "CONNECTION SETTINGS"
        yield FieldSpec("mcp-enabled", "Enabled", group, "toggle")
        yield FieldSpec("mcp-auto-start", "Connect on startup", group, "toggle")
        yield FieldSpec("mcp-auto-reconnect", "Auto-reconnect", group, "toggle")
        yield FieldSpec(
            "mcp-reconnect-attempts",
            "Reconnect attempts",
            group,
            placeholder="Enter zero or a positive integer",
        )
        for key, label in (
            ("mcp-reconnect-backoff", "Retry delay"),
            ("mcp-timeout", "Timeout"),
            ("mcp-health-interval", "Check interval"),
        ):
            yield FieldSpec(
                key, label, group, placeholder="Enter seconds", trailing=f"{v[key]} seconds"
            )


def _optional_json_string_list(raw: str, label: str) -> list[str] | None:
    value = json_value(raw, label)
    if value is None:
        return None
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError(f"{label} must be a JSON string array")
    return value


def _optional_json_mapping(raw: str, label: str) -> dict[str, str] | None:
    value = json_value(raw, label)
    if value is None:
        return None
    if not isinstance(value, Mapping) or any(
        not isinstance(key, str) or not isinstance(item, str) for key, item in value.items()
    ):
        raise ValueError(f"{label} must be a JSON object with string values")
    return dict(value)


def _non_negative_int(raw: str, label: str) -> int:
    value = integer(raw, label)
    if value < 0:
        raise ValueError(f"{label} must not be negative")
    return value
