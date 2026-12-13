import json
from collections.abc import Iterable
from dataclasses import dataclass

from ouro.config import ProviderProtocol, ProviderType
from ouro.config.provider_headers import parse_provider_headers
from ouro.config.provider_models import default_api_path, resolve_provider_connection
from ouro.config.views import ProviderTemplateView, ProviderView
from ouro.tui.runtime.models import TuiProviderConfiguration
from ouro.tui.terminal.theme import DEFAULT_TUI_THEME, TuiTheme, theme_for
from ouro.tui.ui.form import FieldSpec, FormScreen, SaveAction, positive_float
from ouro.tui.ui.menu_parts import Choice, CredentialEdit, credential_trailing

_PROTOCOL_LABELS: dict[ProviderProtocol, str] = {
    "openai-chat-completions": "OpenAI Chat Completions",
    "openai-responses": "OpenAI Responses",
    "anthropic-messages": "Anthropic Messages",
}


@dataclass(frozen=True)
class ProviderSetupProfile:
    """User-facing provider identity with connection defaults."""

    provider_type: ProviderType
    protocol: ProviderProtocol
    display_name: str
    description: str
    base_url: str
    api_path: str
    credential_env: str | None
    endpoint_count: int
    preset: bool
    auth_driver: str = "static"
    notice: str | None = None
    header_count: int = 0

    @classmethod
    def from_template(cls, template: ProviderTemplateView) -> ProviderSetupProfile:
        return cls(
            provider_type=template.provider_type,
            protocol=template.protocol,
            display_name=template.display_name,
            description=template.description,
            base_url=template.base_url,
            api_path=template.api_path,
            credential_env=template.credential_env,
            endpoint_count=template.endpoint_count,
            preset=True,
            auth_driver=template.auth_driver,
            notice=template.notice,
            header_count=len(template.headers),
        )


CUSTOM_PROVIDER_PROFILES = tuple(
    ProviderSetupProfile(
        provider_type="custom",
        protocol=protocol,
        display_name=display_name,
        description=f"Connect a service that implements {display_name}.",
        base_url="",
        api_path=default_api_path(protocol) or "",
        credential_env=None,
        endpoint_count=0,
        preset=False,
    )
    for protocol, display_name in _PROTOCOL_LABELS.items()
)


class ProviderConfigurationScreen(FormScreen):
    """Edit provider settings through the shared grouped inline-edit menu."""

    def __init__(
        self,
        profile: ProviderSetupProfile,
        existing: ProviderView | None = None,
        *,
        theme: TuiTheme = DEFAULT_TUI_THEME,
    ) -> None:
        self._initial_tui_theme = theme
        self._profile = profile
        self._existing = existing
        self._auth_driver = existing.auth_driver if existing is not None else profile.auth_driver
        self._protocol = (
            existing.protocol
            if existing is not None
            else resolve_provider_connection(
                profile.provider_type, profile.protocol, self._auth_driver
            ).protocol
        )
        provider_options = _json_text(existing.provider_options if existing is not None else {})
        values = {
            "provider-api-key": "",
            "provider-api-key-env": _credential_environment(existing),
            "provider-display-name": (
                existing.display_name if existing is not None else profile.display_name
            ),
            "provider-base-url": (existing.base_url if existing is not None else profile.base_url)
            or "",
            "provider-api-path": (existing.api_path if existing is not None else profile.api_path)
            or "",
            "provider-timeout": str(existing.timeout if existing is not None else 60.0),
            "provider-options": provider_options,
            "provider-headers": "",
        }

        if env := values["provider-api-key-env"]:
            values["provider-credential"] = f"env:{env}"
        super().__init__(
            title="EDIT PROVIDER" if existing else "ADD PROVIDER",
            values=values,
            save=SaveAction("provider-save"),
        )

    def _credential_value(self, field_id: str) -> CredentialEdit | None:
        if field_id != "provider-credential":
            return None
        env = self.values["provider-api-key-env"]
        return (
            CredentialEdit("env", f"env:{env}")
            if env
            else CredentialEdit("inline", self.values["provider-api-key"])
        )

    async def _save_credential(self, field_id: str, edit: CredentialEdit) -> tuple[Choice, ...]:
        value = edit.value
        if edit.source == "env":
            value = value.strip().removeprefix("env:").strip()
        if value.strip():
            self.values["provider-api-key"] = value if edit.source == "inline" else ""
            self.values["provider-api-key-env"] = value if edit.source == "env" else ""
        self.values[field_id] = (
            f"env:{self.values['provider-api-key-env']}"
            if self.values["provider-api-key-env"]
            else self.values["provider-api-key"]
        )
        return self.rows()

    def _has_saved_key(self) -> bool:
        return self._existing is not None and self._existing.credential.reference.startswith(
            "inline:"
        )

    def draft(self) -> TuiProviderConfiguration:
        display_name = self.values["provider-display-name"]
        base_url = self.values["provider-base-url"]
        api_path = self.values["provider-api-path"]
        api_key = self.values["provider-api-key"]
        api_key_env = self.values["provider-api-key-env"]
        if not display_name:
            raise ValueError("Display name is required")
        if not base_url:
            raise ValueError("Base URL is required")
        if api_key and api_key_env:
            raise ValueError("Use either an API key or an environment variable")
        timeout = positive_float(self.values["provider-timeout"], "Request timeout")
        provider_options = _json_object(self.values["provider-options"], "Request defaults")
        headers_text = self.values["provider-headers"]
        headers = _json_object(headers_text, "Request headers") if headers_text else None
        if headers is not None:
            parse_provider_headers(headers)
        return TuiProviderConfiguration(
            display_name=display_name,
            provider_type=self._profile.provider_type,
            protocol=self._protocol,
            base_url=base_url,
            api_path=api_path or None,
            api_key=api_key or None,
            api_key_env=api_key_env or None,
            timeout=timeout,
            headers=headers,
            provider_options=(
                None
                if self._existing is not None
                and provider_options == self._existing.provider_options
                else provider_options
            ),
            enabled=self._existing.enabled if self._existing is not None else True,
            make_default=False,
            auth_driver=self._auth_driver,
        )

    def fields(self) -> Iterable[FieldSpec | Choice]:
        v = self.values
        profile = self._profile
        old = self._existing
        if self._auth_driver == "static":
            edit = self._credential_value("provider-credential")
            assert edit is not None
            yield FieldSpec(
                "provider-credential",
                "API key",
                "BASIC",
                "masked",
                trailing=credential_trailing(
                    edit,
                    configured=bool(edit.value) or self._has_saved_key(),
                    theme=theme_for(self),
                ),
                placeholder="blank keeps current credential",
            )
        else:
            yield Choice(
                "provider-authentication",
                "Managed sign-in",
                trailing=self._auth_driver,
                description="Save this provider, then open Authentication to sign in.",
                group="BASIC",
                disabled=True,
            )
        yield from _service_notice_choices(old.notice if old else profile.notice)
        base = FieldSpec(
            "provider-base-url",
            "Base URL",
            "ADVANCED" if profile.preset else "BASIC",
            empty="Required",
        )
        if not profile.preset:
            yield base
        yield FieldSpec("provider-display-name", "Display name", "BASIC", empty="Required")
        if profile.preset:
            yield base
        if old or profile.preset:
            yield Choice(
                "provider-protocol",
                "Protocol",
                trailing=_PROTOCOL_LABELS.get(self._protocol, self._protocol),
                group="ADVANCED",
                disabled=True,
            )
        yield FieldSpec("provider-api-path", "API path", "ADVANCED", empty="Default")
        yield FieldSpec(
            "provider-timeout",
            "Request timeout",
            "ADVANCED",
            trailing=f"{v['provider-timeout']} seconds",
        )
        headers = (
            f"Keep ({len(old.headers)} configured)"
            if old
            else f"Default ({profile.header_count} configured)"
        )
        yield FieldSpec(
            "provider-headers",
            "Request headers",
            "ADVANCED",
            "json",
            trailing="Replace" if v["provider-headers"] else headers,
            description=(
                "Blank keeps existing headers or uses preset defaults; "
                "{} clears; a JSON object replaces all."
            ),
            placeholder="JSON headers; blank uses existing or preset headers",
        )
        yield FieldSpec(
            "provider-options",
            "Request defaults",
            "ADVANCED",
            "json",
            trailing=_json_summary(v["provider-options"]),
            placeholder="Enter a JSON object",
        )


def profile_for_provider(
    provider: ProviderView, templates: tuple[ProviderTemplateView, ...]
) -> ProviderSetupProfile:
    template = next(
        (
            item
            for item in templates
            if item.provider_type == provider.provider_type and item.protocol == provider.protocol
        ),
        None,
    )
    if template is not None:
        return ProviderSetupProfile.from_template(template)
    profile = next(
        (
            item
            for item in CUSTOM_PROVIDER_PROFILES
            if item.provider_type == provider.provider_type and item.protocol == provider.protocol
        ),
        None,
    )
    if profile is None:
        raise ValueError(
            f"Unsupported provider connection: {provider.provider_type}/{provider.protocol}"
        )
    return profile


def _credential_environment(existing: ProviderView | None) -> str:
    if existing is not None and existing.auth_driver == "static":
        reference = existing.credential.reference
        if reference.startswith("env:"):
            return reference.removeprefix("env:")
    return ""


def _json_text(value: dict[str, object]) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _json_object(raw: str, label: str) -> dict[str, object]:
    normalized = raw.strip()
    if not normalized:
        return {}
    try:
        parsed = json.loads(normalized)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{label} must be valid JSON") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"{label} must be a JSON object")
    return parsed


def _json_summary(raw: str) -> str:
    try:
        value = _json_object(raw, "Request options")
    except ValueError:
        return "Invalid JSON"
    return "None" if not value else f"{len(value)} fields"


def _service_notice_choices(notice: str | None) -> tuple[Choice, ...]:
    if notice is None:
        return ()
    return (
        Choice(
            "service-notice", "Service limits", description=notice, group="BASIC", disabled=True
        ),
    )
