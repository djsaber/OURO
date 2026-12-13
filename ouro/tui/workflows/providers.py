from collections.abc import Sequence
from typing import TYPE_CHECKING, cast

from ouro.config.views import ProviderView
from ouro.tui.runtime.models import TuiProviderConfiguration
from ouro.tui.terminal.theme import DEFAULT_TUI_THEME, TuiTheme
from ouro.tui.ui.editors import ConfirmationScreen
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.ui.menu_parts import Choice, display_sort_key
from ouro.tui.workflows.context import WorkflowContext
from ouro.tui.workflows.endpoints import EndpointWorkflows, _provider_choice, _sorted_providers

if TYPE_CHECKING:
    from ouro.tui.workflows.provider_forms import ProviderSetupProfile


class ProviderWorkflows:
    """Own keyboard-first workflows for providers and their endpoints."""

    def __init__(self, navigation: WorkflowContext) -> None:
        self._ui = navigation
        self.endpoints = EndpointWorkflows(navigation)

    async def choose_providers(self, *, menu: ChoiceScreen) -> None:
        async def refresh_providers() -> tuple[Choice, ...] | None:
            with self._ui.reporting("Could not load providers"):
                refreshed = await self._ui.client.config.provider_catalog()
                return _provider_catalog_choices(refreshed.providers, theme=self._ui.theme())
            return None

        async def select_provider(provider_id: str) -> tuple[Choice, ...] | None:
            if provider_id == "add-provider":
                await self.add_provider(menu=menu)
                return None
            try:
                refreshed = await self._ui.client.config.provider_catalog()
            except Exception as exc:  # noqa: BLE001
                self._ui.notify_error(exc, title="Could not load providers")
                return None
            provider = next(
                (item for item in refreshed.providers if item.provider_id == provider_id), None
            )
            if provider is None:
                return _provider_catalog_choices(refreshed.providers, theme=self._ui.theme())
            await self._manage_provider(provider, menu=menu)
            return None

        choices = await refresh_providers()
        if choices is None:
            return
        menu.push_page(
            title="PROVIDERS",
            placeholder="Filter providers…",
            choices=choices,
            on_select=select_provider,
            on_refresh=refresh_providers,
        )

    async def add_provider(self, *, menu: ChoiceScreen | None = None) -> None:
        from ouro.tui.workflows.provider_forms import CUSTOM_PROVIDER_PROFILES, ProviderSetupProfile

        try:
            templates = await self._ui.client.config.provider_templates()
        except Exception as exc:  # noqa: BLE001
            self._ui.notify_error(exc, title="Could not load providers")
            return
        profiles = {
            f"preset:{template.template_id}": ProviderSetupProfile.from_template(template)
            for template in templates
        }
        profiles.update(
            {f"custom:{profile.protocol}": profile for profile in CUSTOM_PROVIDER_PROFILES}
        )
        choices = (
            *(
                Choice(
                    f"preset:{template.template_id}",
                    template.display_name,
                    trailing=f"{template.endpoint_count} endpoints",
                    group="Ready to use",
                )
                for template in sorted(
                    templates,
                    key=lambda item: display_sort_key(item.display_name, fallback=item.template_id),
                )
            ),
            *(
                Choice(
                    f"custom:{profile.protocol}",
                    profile.display_name,
                    trailing=profile.protocol,
                    group="Custom connection",
                )
                for profile in sorted(
                    CUSTOM_PROVIDER_PROFILES,
                    key=lambda item: display_sort_key(item.display_name, fallback=item.protocol),
                )
            ),
        )
        if menu is not None:

            async def select_profile(selected: str) -> tuple[Choice, ...] | None:
                await self._create_provider(profiles[selected], menu=menu)
                return None

            menu.push_page(
                title="ADD PROVIDER",
                placeholder="Choose a provider type…",
                choices=choices,
                on_select=select_profile,
            )
            return
        selected = await self._ui.choose(
            ChoiceScreen(
                title="ADD PROVIDER", placeholder="Choose a provider type…", choices=choices
            )
        )
        if selected is None:
            return
        await self._create_provider(profiles[selected])

    async def _create_provider(
        self, profile: ProviderSetupProfile, *, menu: ChoiceScreen | None = None
    ) -> None:
        from ouro.tui.workflows.provider_forms import ProviderConfigurationScreen

        screen = ProviderConfigurationScreen(profile, theme=self._ui.theme())
        draft = await (menu.open_child(screen) if menu is not None else self._ui.choose(screen))
        if draft is None:
            return
        provider_draft = cast(TuiProviderConfiguration, draft)
        with self._ui.reporting("Could not add the provider"):
            provider = await self._ui.client.config.add_provider(provider_draft)
            suffix = (
                f"Preset endpoints: {provider.endpoint_count}"
                if provider.endpoint_count
                else "add a model endpoint to start using this provider"
            )
            self._ui.notify(
                self._ui.theme().inline_separator.join(
                    (f"Provider added: {provider.display_name}", suffix)
                ),
                markup=False,
            )

    async def _manage_provider(self, provider: ProviderView, *, menu: ChoiceScreen) -> None:
        choices = _provider_management_choices(provider, theme=self._ui.theme())

        async def refresh_provider_actions() -> tuple[Choice, ...] | None:
            nonlocal provider
            with self._ui.reporting("Could not load providers"):
                catalog = await self._ui.client.config.provider_catalog()
                refreshed = next(
                    (
                        item
                        for item in catalog.providers
                        if item.provider_id == provider.provider_id
                    ),
                    None,
                )
                if refreshed is None:
                    return ()
                provider = refreshed
                return _provider_management_choices(provider, theme=self._ui.theme())
            return None

        async def select_action(selected: str) -> tuple[Choice, ...] | None:
            nonlocal provider
            if selected == "authentication":
                await self._manage_provider_authentication(provider, menu=menu)
            elif selected == "edit":
                await self._edit_provider(provider, menu=menu)
            elif selected == "reset":
                if await self._reset_provider(provider, menu=menu):
                    await menu.pop_page_refreshed()
            elif selected == "toggle":
                saved = await self._set_provider_enabled(provider, enabled=not provider.enabled)
                if saved is None:
                    return None
                provider = saved
                catalog = await self._ui.client.config.provider_catalog()
                menu.update_parent_choices(
                    _provider_catalog_choices(catalog.providers, theme=self._ui.theme()),
                    initial_value=provider.provider_id,
                )
                return _provider_management_choices(provider, theme=self._ui.theme())
            elif selected == "endpoints":
                await self.endpoints.choose_endpoints(provider, menu=menu)
            elif selected == "remove":
                if await self._remove_provider(provider, menu=menu):
                    await menu.pop_page_refreshed()
            return None

        menu.push_page(
            title=self._ui.theme().inline_separator.join(("PROVIDER", provider.display_name)),
            placeholder=None,
            choices=choices,
            on_select=select_action,
            on_refresh=refresh_provider_actions,
        )

    async def _manage_provider_authentication(
        self, provider: ProviderView, *, menu: ChoiceScreen
    ) -> None:
        from ouro.tui.workflows.provider_auth import ProviderAuthenticationScreen

        try:
            service = self._ui.client.config.provider_auth()
        except Exception as exc:  # noqa: BLE001 - injected runtimes may omit authentication.
            self._ui.notify_error(exc, title="Sign-in settings unavailable")
            return
        try:
            catalog = await self._ui.client.config.provider_catalog()
        except Exception as exc:  # noqa: BLE001 - configuration errors are user-visible.
            self._ui.notify_error(exc, title="Could not load providers")
            return
        provider_names = {item.provider_id: item.display_name for item in catalog.providers}
        screen = ProviderAuthenticationScreen(
            service, provider.provider_id, provider_names=provider_names, theme=self._ui.theme()
        )
        await menu.open_child(screen)

    async def _edit_provider(self, provider: ProviderView, *, menu: ChoiceScreen) -> None:
        from ouro.tui.workflows.provider_forms import (
            ProviderConfigurationScreen,
            profile_for_provider,
        )

        try:
            templates = await self._ui.client.config.provider_templates()
            profile = profile_for_provider(provider, templates)
        except Exception as exc:  # noqa: BLE001
            self._ui.notify_error(exc, title="Provider settings")
            return
        screen = ProviderConfigurationScreen(profile, existing=provider, theme=self._ui.theme())
        draft = await menu.open_child(screen)
        if draft is None:
            return
        provider_draft = cast(TuiProviderConfiguration, draft)
        with self._ui.reporting("Provider settings"):
            saved = await self._ui.client.config.update_provider(
                provider.provider_id, provider_draft
            )
            self._ui.notify(
                f"Saved {saved.display_name}. The provider settings apply from the next request.",
                markup=False,
            )

    async def _reset_provider(self, provider: ProviderView, *, menu: ChoiceScreen) -> bool:
        if not await ConfirmationScreen.ask(
            menu,
            title="RESET PROVIDER",
            message=f"Reset {provider.display_name} to defaults and remove custom endpoints?",
            confirm_label="Reset",
        ):
            return False
        with self._ui.reporting("Could not reset the provider"):
            await self._ui.client.config.reset_provider(provider.provider_id)
            self._ui.notify("Provider reset.")
            return True
        return False

    async def _set_provider_enabled(
        self, provider: ProviderView, *, enabled: bool
    ) -> ProviderView | None:
        with self._ui.reporting("Could not change the provider status"):
            saved = await self._ui.client.config.set_provider_enabled(
                provider.provider_id, enabled=enabled
            )
            return saved
        return None

    async def _remove_provider(self, provider: ProviderView, *, menu: ChoiceScreen) -> bool:
        if provider.default:
            return False
        if not await ConfirmationScreen.ask(
            menu,
            title="DELETE PROVIDER",
            message=(
                f"Delete {provider.display_name} and all of its endpoints from your settings?"
            ),
            confirm_label="Delete",
        ):
            return False
        with self._ui.reporting("Could not delete the provider"):
            catalog = await self._ui.client.config.provider_catalog()
            if any(
                item.provider_id == provider.provider_id and item.default
                for item in catalog.providers
            ):
                self._ui.notify(
                    "Select a default model from another provider before deleting this provider.",
                    severity="warning",
                )
                return False
            await self._ui.client.config.remove_provider(provider.provider_id)
            self._ui.notify(
                f"Removed {provider.display_name}. Future requests cannot use this provider.",
                markup=False,
            )
            return True
        return False


def _provider_catalog_choices(
    providers: Sequence[ProviderView], *, theme: TuiTheme = DEFAULT_TUI_THEME
) -> tuple[Choice, ...]:
    ordered = _sorted_providers(providers)
    return (
        *(_provider_choice(provider, theme=theme) for provider in ordered),
        Choice("add-provider", "+"),
    )


def _provider_management_choices(
    provider: ProviderView, *, theme: TuiTheme = DEFAULT_TUI_THEME
) -> tuple[Choice, ...]:
    choices = [Choice("edit", "Edit"), Choice("authentication", "Authentication")]
    if provider.notice:
        choices.append(
            Choice("service-notice", "Service limits", description=provider.notice, disabled=True)
        )
    if provider.template_origin == "inline":
        choices.append(Choice("reset", "Reset", destructive=True))
    choices.extend(
        (
            Choice("endpoints", "Endpoints"),
            Choice(
                "toggle", "Disable" if provider.enabled else "Enable", disabled=provider.default
            ),
            Choice(
                "remove",
                "Delete",
                accent=None if provider.default else theme.danger,
                disabled=provider.default,
                destructive=not provider.default,
            ),
        )
    )
    return tuple(choices)
