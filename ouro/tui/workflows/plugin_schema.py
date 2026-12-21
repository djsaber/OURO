import json
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from typing import Literal, cast

from pydantic import JsonValue, SecretStr

from ouro.config.plugin_settings import (
    PluginConfigurationCandidate,
    PluginConfigurationPreview,
    PluginConfigurationResult,
    PluginConfigurationView,
)
from ouro.kernel.values import ConfigurationIssue
from ouro.serialization import InlinePluginCredential
from ouro.tui.terminal.theme import DEFAULT_TUI_THEME, TuiTheme, theme_for
from ouro.tui.ui.editors import ConfirmationScreen
from ouro.tui.ui.form import FieldSpec, FormScreen
from ouro.tui.ui.menu_parts import Choice, CredentialEdit, credential_trailing, toggle_label


@dataclass(frozen=True)
class ConfigurationField:
    key: str
    title: str
    description: str
    required: bool
    kind: Literal["string", "integer", "number", "select", "json"]
    schema: dict[str, JsonValue]
    options: tuple[JsonValue, ...] = ()

    @property
    def is_toggle(self) -> bool:
        return (
            len(self.options) == 2
            and all(type(value) is bool for value in self.options)
            and self.options[0] is not self.options[1]
        )

    @property
    def nullable(self) -> bool:
        types = self.schema.get("type")
        return isinstance(types, list) and "null" in types


def configuration_fields(document: dict[str, JsonValue]) -> tuple[ConfigurationField, ...]:
    """Project editor hints; the application remains the only Schema validator."""

    properties = document.get("properties", {})
    if not isinstance(properties, dict):
        return ()
    required = document.get("required", [])
    fields = []
    for key, definition in properties.items():
        schema = _resolve(definition, document)
        kind: Literal["string", "integer", "number", "select", "json"] = "json"
        options: tuple[JsonValue, ...] = ()
        if not any(
            name in schema
            for name in ("$ref", "$dynamicRef", "allOf", "anyOf", "oneOf", "if", "not")
        ):
            enum = schema.get("enum")
            types = schema.get("type")
            if isinstance(enum, list):
                kind, options = "select", tuple(enum)
            elif "const" in schema:
                kind, options = "select", (schema["const"],)
            else:
                types = types if isinstance(types, list) else [types]
                concrete = [value for value in types if value != "null"]
                if concrete == ["boolean"]:
                    kind, options = (
                        "select",
                        (False, True, None) if "null" in types else (False, True),
                    )
                elif concrete == ["string"]:
                    kind = "string"
                elif concrete == ["integer"]:
                    kind = "integer"
                elif concrete == ["number"]:
                    kind = "number"
        fields.append(
            ConfigurationField(
                key=key,
                title=str(schema.get("title", key)),
                description=str(schema.get("description", "")),
                required=isinstance(required, list) and key in required,
                kind=kind,
                schema=schema,
                options=options,
            )
        )
    return tuple(fields)


def json_text(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def schema_placeholder(schema: JsonValue, document: dict[str, JsonValue]) -> str:
    return json_text(_example(schema, document, depth=0))


def _resolve(
    schema: JsonValue, document: dict[str, JsonValue], seen: frozenset[str] = frozenset()
) -> dict[str, JsonValue]:
    if not isinstance(schema, dict):
        return {}
    reference = schema.get("$ref")
    if not isinstance(reference, str) or not reference.startswith("#/") or reference in seen:
        return schema
    if set(schema) - {"$ref", "title", "description", "examples", "default", "deprecated"}:
        return schema
    target: JsonValue = document
    for part in reference[2:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        if not isinstance(target, dict) or part not in target:
            return schema
        target = target[part]
    resolved = _resolve(target, document, seen | {reference})
    return {**resolved, **{key: value for key, value in schema.items() if key != "$ref"}}


def _example(schema: JsonValue, document: dict[str, JsonValue], *, depth: int) -> JsonValue:
    schema = _resolve(schema, document)
    examples = schema.get("examples")
    if isinstance(examples, list) and examples:
        return examples[0]
    if "default" in schema:
        return schema["default"]
    if "const" in schema:
        return schema["const"]
    enum = schema.get("enum")
    if isinstance(enum, list) and enum:
        return enum[0]
    if depth >= 3:
        return None
    for keyword in ("oneOf", "anyOf", "allOf"):
        branches = schema.get(keyword)
        if isinstance(branches, list) and branches:
            return _example(branches[0], document, depth=depth + 1)
    types = schema.get("type")
    kind = types[0] if isinstance(types, list) and types else types
    if kind == "object" or "properties" in schema:
        properties = schema.get("properties", {})
        if isinstance(properties, dict):
            return {
                key: _example(value, document, depth=depth + 1)
                for key, value in list(properties.items())[:8]
            }
    if kind == "array":
        prefix = schema.get("prefixItems")
        if isinstance(prefix, list):
            return [_example(item, document, depth=depth + 1) for item in prefix[:8]]
        return [_example(schema.get("items", {}), document, depth=depth + 1)]
    if kind == "boolean":
        return False
    if kind in ("integer", "number"):
        bound = schema.get("minimum", 0)
        return bound if isinstance(bound, int | float) else 0
    if kind == "string":
        return "example"
    return None


class PluginConfigurationScreen(FormScreen[PluginConfigurationResult]):
    """Edit a full application draft with shared menus, inputs and explicit application."""

    def __init__(
        self,
        view: PluginConfigurationView,
        *,
        preview: Callable[[PluginConfigurationCandidate], Awaitable[PluginConfigurationPreview]],
        apply: Callable[[PluginConfigurationCandidate], Awaitable[PluginConfigurationResult]],
        reload: Callable[[], Awaitable[PluginConfigurationView]],
        theme: TuiTheme = DEFAULT_TUI_THEME,
    ) -> None:
        self._initial_tui_theme = theme
        self._view = view
        self._draft = view.candidate()
        self.schema_fields = {
            f"field:{index}": field
            for index, field in enumerate(configuration_fields(view.schema_document or {}))
        }
        self._preview = preview
        self._apply = apply
        self._reload = reload
        self._issues = view.issues
        self._busy = False
        super().__init__(
            title=theme_for(self).inline_separator.join(("EDIT PLUGIN", view.name)),
            placeholder="Filter settings…",
            save=None,
        )

    def has_unsaved_changes(self) -> bool:
        return (
            self._draft.values != self._view.values
            or self._draft.credential_refs != self._view.credential_refs
        )

    async def _select_choice(self, selected: str) -> None:
        if self._busy:
            return
        field = self.schema_fields.get(selected)
        if (
            self._editing_value == selected
            and field
            and field.kind == "string"
            and self.editor.text == ""
            and self._draft.values.get(field.key) is None
        ):
            await self._save_edit(self._save_field(selected, ""), selected=selected)
            return
        await super()._select_choice(selected)

    async def activate(self, selected: str) -> None:
        field = self.schema_fields.get(selected)
        if selected == "save":
            await self._submit()
            return
        if selected == "preview":
            await self._check()
            return
        if selected == "reload":
            if await ConfirmationScreen.ask(
                self,
                "RELOAD CONFIGURATION",
                "Discard your unsaved changes and reload the saved settings?",
                confirm_label="Discard and reload",
            ):
                try:
                    with self.loading_choice("reload"):
                        self._view = await self._reload()
                    self._draft = self._view.candidate()
                    self._issues = self._view.issues
                except Exception as exc:
                    self.notify(str(exc), severity="error", markup=False)
            return
        if selected in {"unset", "null"}:
            choices = tuple(
                Choice(key, field.title)
                for key, field in self.schema_fields.items()
                if selected == "unset" or (field.nullable)
            )
            key = await self.pick(
                "CLEAR VALUE" if selected == "unset" else "SET TO NULL",
                choices,
                placeholder="Filter settings…",
            )
            if key in self.schema_fields:
                name = self.schema_fields[key].key
                if selected == "unset":
                    self._draft.values.pop(name, None)
                else:
                    self._draft.values[name] = None
                await self._check()
            return
        if field is not None and field.is_toggle:
            current = self._draft.values.get(field.key, field.schema.get("default", False))
            self._draft.values[field.key] = not current
            await self._check()
            return
        if field is not None and field.kind == "select":
            options = tuple(
                Choice(str(index), json_text(option)) for index, option in enumerate(field.options)
            )
            current_option: str | None = "unset"
            if field.key in self._draft.values:
                value = json_text(self._draft.values[field.key])
                current_option = next(
                    (option.value for option in options if option.label == value), None
                )
            choice = await self.pick(
                field.title,
                (
                    Choice("unset", "Use default" if "default" in field.schema else "Clear value"),
                    *options,
                ),
                placeholder="Filter values…" if len(options) >= self._list.size.height else None,
                initial_value=current_option,
            )
            if choice == "unset":
                self._draft.values.pop(field.key, None)
            elif choice is not None:
                self._draft.values[field.key] = json.loads(json_text(field.options[int(choice)]))
            else:
                return
            await self._check()
            return

    def _credential_value(self, field_id: str) -> CredentialEdit | None:
        if not field_id.startswith("credential:"):
            return None
        binding = self._draft.credential_refs.get(field_id.removeprefix("credential:"))
        if isinstance(binding, str):
            return CredentialEdit("env", binding)
        return CredentialEdit("inline", binding.value.get_secret_value() if binding else "")

    async def _save_credential(self, field_id: str, edit: CredentialEdit) -> tuple[Choice, ...]:
        slot = field_id.removeprefix("credential:")
        value = edit.value if edit.source == "inline" else edit.value.strip()
        if value:
            self._draft.credential_refs[slot] = (
                InlinePluginCredential(value=SecretStr(value)) if edit.source == "inline" else value
            )
        else:
            self._draft.credential_refs.pop(slot, None)
        await self._check()
        return self.rows()

    async def _save_field(self, field_id: str, value: str) -> tuple[Choice, ...] | None:
        try:
            if field_id == "values-json":
                parsed = _parse_json(value)
                if not isinstance(parsed, dict):
                    raise ValueError("Settings must be a JSON object.")
                self._draft.values = parsed
            else:
                field = self.schema_fields[field_id]
                parsed = value if field.kind == "string" else _parse_json(value)
                if field.kind in {"integer", "number"} and (
                    isinstance(parsed, bool) or not isinstance(parsed, int | float)
                ):
                    raise ValueError("Enter a JSON number.")
                self._draft.values[field.key] = parsed
        except ValueError as exc:
            self.notify(str(exc), severity="error", markup=False)
            return None
        await self._check()
        return self.rows()

    async def _check(self) -> PluginConfigurationPreview | None:
        try:
            with self.loading_choice(self._selected_value()):
                result = await self._preview(self._draft)
            self._issues = result.issues
            return result
        except Exception as exc:
            self.notify(str(exc), severity="error", markup=False)
            return None

    async def _submit(self) -> None:
        self._busy = True
        try:
            result = await self._check()
            if result is not None and result.valid:
                with self.loading_choice("save"):
                    applied = await self._apply(result.candidate)
                self.dismiss(applied)  # type: ignore[arg-type]
                return
        except Exception as exc:
            self.notify(str(exc), severity="error", markup=False)
        finally:
            self._busy = False

    def fields(self) -> Iterator[FieldSpec | Choice]:
        theme = theme_for(self)
        document = self._view.schema_document or {}
        for field_id, field in self.schema_fields.items():
            value = self._draft.values.get(field.key)
            present = field.key in self._draft.values
            description = field.description
            constraints = [
                f"{key}: {json_text(field.schema[key])}"
                for key in (
                    "minimum",
                    "maximum",
                    "exclusiveMinimum",
                    "exclusiveMaximum",
                    "multipleOf",
                    "minLength",
                    "maxLength",
                    "pattern",
                    "format",
                )
                if key in field.schema
            ]
            if constraints:
                description = " · ".join(filter(None, (description, ", ".join(constraints))))
            placeholder = schema_placeholder(field.schema, document)
            if field.kind == "json":
                placeholder = f"Example: {placeholder}"
            placeholder = theme.inline_separator.join(filter(None, (placeholder, description)))
            trailing = json_text(value) if present else ""
            badge = "required" if field.required and not present else ""
            if field.is_toggle:
                if isinstance(value, bool):
                    trailing = toggle_label(value)
                elif not present and not field.required:
                    badge = "Default"
                yield Choice(
                    field_id,
                    field.title,
                    group="SETTINGS",
                    trailing=trailing,
                    trailing_badge=badge,
                    enabled_state=value if isinstance(value, bool) else None,
                )
                continue
            self.values[field_id] = (
                (value if isinstance(value, str) else "") if field.kind == "string" else trailing
            )
            yield FieldSpec(
                field_id,
                field.title,
                "SETTINGS",
                "select"
                if field.kind == "select"
                else "text"
                if field.kind == "string"
                else "json",
                trailing=trailing,
                badge=badge,
                placeholder=placeholder,
            )
        if self._view.schema_document is not None:
            self.values["values-json"] = json_text(self._draft.values)
            yield FieldSpec(
                "values-json",
                "Settings (JSON)",
                "SETTINGS",
                "json",
                trailing=self.values["values-json"] if self._draft.values else "",
                placeholder=f"Example: {schema_placeholder(document, document)}",
            )
        for slot in self._view.credential_slots:
            binding = self._draft.credential_refs.get(slot.slot)
            field_id = f"credential:{slot.slot}"
            edit = self._credential_value(field_id)
            assert edit is not None
            self.values[field_id] = edit.value
            yield FieldSpec(
                field_id,
                slot.title,
                "CREDENTIALS",
                "masked",
                trailing=credential_trailing(edit, configured=bool(binding), theme=theme),
                badge="required" if slot.required and not binding else "",
                placeholder=theme.inline_separator.join(
                    filter(None, ("blank to unbind", slot.description))
                ),
            )
        for key, issue in _issue_rows(self._issues):
            yield Choice(
                f"issue:{key}",
                issue.path or "Configuration",
                description=issue.message,
                trailing=issue.code,
                group="VALIDATION",
                disabled=True,
            )
        yield Choice(
            "unset",
            "Clear value",
            group="ACTIONS",
            disabled=not self.schema_fields,
        )
        nullable = any(field.nullable for field in self.schema_fields.values())
        yield Choice(
            "null",
            "Set to null",
            trailing="Nullable fields",
            group="ACTIONS",
            disabled=not nullable,
        )
        yield Choice("preview", "Check settings", group="ACTIONS")
        yield Choice("reload", "Reload", trailing="Discard draft", group="ACTIONS")
        yield Choice(
            "save",
            "Apply",
            group="ACTIONS",
            trailing="Current host" if self._view.enabled else "Save only",
        )


def _issue_rows(
    issues: tuple[ConfigurationIssue, ...], prefix: str = ""
) -> Iterator[tuple[str, ConfigurationIssue]]:
    for index, issue in enumerate(issues):
        key = f"{prefix}{index}"
        yield key, issue
        yield from _issue_rows(issue.children, f"{key}.")


def _parse_json(value: str) -> JsonValue:
    def reject_constant(_value: str) -> None:
        raise ValueError("JSON numbers must be finite.")

    try:
        parsed = json.loads(value, parse_constant=reject_constant)
        json.dumps(parsed, allow_nan=False)
        return cast(JsonValue, parsed)
    except json.JSONDecodeError:
        raise ValueError("Enter valid JSON.") from None
