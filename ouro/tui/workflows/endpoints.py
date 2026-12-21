from collections.abc import Sequence

from ouro.config.views import ProviderEndpointView, ProviderView
from ouro.tui.terminal.theme import DEFAULT_TUI_THEME, TuiTheme
from ouro.tui.ui.editors import ConfirmationScreen
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.ui.menu_parts import Choice, display_sort_key, model_name_sort_key
from ouro.tui.workflows.context import WorkflowContext


class EndpointWorkflows:
    """Own keyboard-first workflows for providers and their endpoints."""

    def __init__(self, navigation: WorkflowContext) -> None:
        self._ui = navigation

    async def choose_endpoint_action(self, action: str, *, menu: ChoiceScreen) -> None:
        if action not in {"list", "add", "use"}:
            self._ui.notify_error(f"Unknown endpoint action: {action}")
            return
        try:
            catalog = await self._ui.client.config.provider_catalog()
        except Exception as exc:  # noqa: BLE001
            self._ui.notify_error(exc, title="Could not load providers")
            return
        if action == "add":
            providers = _sorted_providers(catalog.providers)
            if not providers:
                return
            providers_by_id = {provider.provider_id: provider for provider in providers}

            async def refresh_provider_choices() -> tuple[Choice, ...] | None:
                with self._ui.reporting("Could not load providers"):
                    refreshed = await self._ui.client.config.provider_catalog()
                    providers_by_id.clear()
                    providers_by_id.update(
                        {provider.provider_id: provider for provider in refreshed.providers}
                    )
                    return tuple(
                        _provider_choice(provider, theme=self._ui.theme())
                        for provider in _sorted_providers(tuple(providers_by_id.values()))
                    )
                return None

            async def select_provider(provider_id: str) -> tuple[Choice, ...] | None:
                await self._edit_endpoint(providers_by_id[provider_id], None, menu=menu)
                return None

            menu.push_page(
                title=self._ui.theme().inline_separator.join(("ADD ENDPOINT", "PROVIDER")),
                placeholder="Choose a provider…",
                choices=tuple(
                    _provider_choice(provider, theme=self._ui.theme()) for provider in providers
                ),
                on_select=select_provider,
                on_refresh=refresh_provider_choices,
            )
            return

        routes = _endpoint_routes(catalog.providers)
        if not routes:
            return

        async def route_choices(providers: list[ProviderView]) -> tuple[Choice, ...]:
            default_endpoint = _global_default_endpoint(providers)
            selected_endpoint = await self._ui.client.selected_model_key()
            return tuple(
                _endpoint_route_choice(
                    provider,
                    endpoint,
                    default_endpoint=default_endpoint,
                    selected_endpoint=selected_endpoint,
                    theme=self._ui.theme(),
                )
                for provider, endpoint in routes.values()
            )

        async def refresh_routes() -> tuple[Choice, ...] | None:
            nonlocal routes
            try:
                refreshed = await self._ui.client.config.provider_catalog()
            except Exception as exc:  # noqa: BLE001
                self._ui.notify_error(exc, title="Could not load model endpoints")
                return None
            routes = _endpoint_routes(refreshed.providers)
            return await route_choices(refreshed.providers)

        if action == "use":

            async def save_default(route: str) -> bool:
                provider, endpoint = routes[route]
                return await self._use_endpoint(provider.provider_id, endpoint.endpoint_id)

            menu.push_picker(
                "SET DEFAULT ENDPOINT",
                await route_choices(catalog.providers),
                current=_global_default_endpoint(catalog.providers),
                mark_current=False,
                save=save_default,
                placeholder="Filter endpoints…",
                on_refresh=refresh_routes,
            )
            return

        async def select_route(route: str) -> None:
            provider, endpoint = routes[route]
            await self._manage_endpoint(provider, endpoint, menu=menu)

        menu.push_page(
            title="ENDPOINTS",
            placeholder="Filter endpoints…",
            choices=await route_choices(catalog.providers),
            on_select=select_route,
            on_refresh=refresh_routes,
        )

    async def choose_endpoints(self, provider: ProviderView, *, menu: ChoiceScreen) -> None:
        try:
            catalog = await self._ui.client.config.provider_endpoints(provider.provider_id)
        except Exception as exc:  # noqa: BLE001
            self._ui.notify_error(exc, title="Could not load model endpoints")
            return
        candidates = _sorted_endpoints(catalog.endpoints)
        choices = _provider_endpoint_choices(
            provider,
            candidates,
            selected_endpoint=await self._ui.client.selected_model_key(),
            include_add=True,
            theme=self._ui.theme(),
        )
        endpoints = {endpoint.endpoint_id: endpoint for endpoint in candidates}

        async def refresh_endpoints() -> tuple[Choice, ...] | None:
            nonlocal provider
            try:
                refreshed = await self._ui.client.config.provider_catalog()
            except Exception as exc:  # noqa: BLE001
                self._ui.notify_error(exc, title="Could not load model endpoints")
                return None
            current_provider = next(
                (item for item in refreshed.providers if item.provider_id == provider.provider_id),
                None,
            )
            if current_provider is None:
                return ()
            provider = current_provider
            refreshed_candidates = _sorted_endpoints(provider.endpoints)
            endpoints.clear()
            endpoints.update({endpoint.endpoint_id: endpoint for endpoint in refreshed_candidates})
            return _provider_endpoint_choices(
                provider,
                refreshed_candidates,
                selected_endpoint=await self._ui.client.selected_model_key(),
                include_add=True,
                theme=self._ui.theme(),
            )

        async def select_endpoint(endpoint_id: str) -> tuple[Choice, ...] | None:
            if endpoint_id == "add-endpoint":
                await self._edit_endpoint(provider, None, menu=menu)
                return await refresh_endpoints()
            endpoint = endpoints[endpoint_id]
            await self._manage_endpoint(provider, endpoint, menu=menu)
            return None

        menu.push_page(
            title=self._ui.theme().inline_separator.join(("ENDPOINTS", provider.display_name)),
            placeholder="Filter endpoints…",
            choices=choices,
            on_select=select_endpoint,
            on_refresh=refresh_endpoints,
        )

    async def _manage_endpoint(
        self, provider: ProviderView, endpoint: ProviderEndpointView, *, menu: ChoiceScreen
    ) -> None:
        choices = _endpoint_management_choices(provider, endpoint, theme=self._ui.theme())

        async def refresh_endpoint_actions() -> tuple[Choice, ...] | None:
            nonlocal provider, endpoint
            try:
                catalog = await self._ui.client.config.provider_catalog()
            except Exception as exc:  # noqa: BLE001
                self._ui.notify_error(exc, title="Could not load model endpoints")
                return None
            refreshed_provider = next(
                (item for item in catalog.providers if item.provider_id == provider.provider_id),
                None,
            )
            if refreshed_provider is None:
                return ()
            refreshed_endpoint = next(
                (
                    item
                    for item in refreshed_provider.endpoints
                    if item.endpoint_id == endpoint.endpoint_id
                ),
                None,
            )
            if refreshed_endpoint is None:
                return ()
            provider = refreshed_provider
            endpoint = refreshed_endpoint
            return _endpoint_management_choices(provider, endpoint, theme=self._ui.theme())

        async def select_action(selected: str) -> tuple[Choice, ...] | None:
            if selected == "edit":
                await self._edit_endpoint(provider, endpoint, menu=menu)
            elif selected == "use":
                if await self._use_endpoint(provider.provider_id, endpoint.endpoint_id):
                    return await refresh_endpoint_actions()
            elif selected == "remove":
                if await self._remove_endpoint(provider, endpoint, menu=menu):
                    await menu.pop_page_refreshed()
            return None

        menu.push_page(
            title=self._ui.theme().inline_separator.join(
                ("ENDPOINT", endpoint.display_name or endpoint.model_id)
            ),
            placeholder=None,
            choices=choices,
            on_select=select_action,
            on_refresh=refresh_endpoint_actions,
        )

    async def _edit_endpoint(
        self, provider: ProviderView, existing: ProviderEndpointView | None, *, menu: ChoiceScreen
    ) -> None:
        from ouro.tui.workflows.endpoint_form import EndpointConfigurationScreen

        screen = EndpointConfigurationScreen(provider, existing=existing, theme=self._ui.theme())
        draft = await menu.open_child(screen)
        if draft is None:
            return
        with self._ui.reporting("Could not save the endpoint"):
            saved = (
                await self._ui.client.config.add_endpoint(provider.provider_id, draft)
                if existing is None
                else await self._ui.client.config.update_endpoint(
                    provider.provider_id, existing.endpoint_id, draft
                )
            )
            action = "added" if existing is None else "saved"
            self._ui.notify(
                f"Endpoint {action}: {saved.display_name or saved.model_id}. "
                "The change applies from the next request.",
                markup=False,
            )

    async def _use_endpoint(self, provider_id: str, endpoint_id: str) -> bool:
        with self._ui.reporting("Could not select the endpoint"):
            await self._ui.client.config.use_endpoint(provider_id, endpoint_id)
            return True
        return False

    async def _remove_endpoint(
        self, provider: ProviderView, endpoint: ProviderEndpointView, *, menu: ChoiceScreen
    ) -> bool:
        if _is_global_default_endpoint(provider, endpoint):
            return False
        endpoint_label = endpoint.display_name or endpoint.model_id
        if not await ConfirmationScreen.ask(
            menu,
            title="DELETE ENDPOINT",
            message=f"Delete {endpoint_label} from {provider.display_name}?",
            confirm_label="Delete",
        ):
            return False
        with self._ui.reporting("Could not delete the endpoint"):
            catalog = await self._ui.client.config.provider_catalog()
            if _global_default_endpoint(catalog.providers) == (
                f"{provider.provider_id}/{endpoint.endpoint_id}"
            ):
                self._ui.notify(
                    "Select another default model before deleting this endpoint.",
                    severity="warning",
                )
                return False
            await self._ui.client.config.remove_endpoint(provider.provider_id, endpoint.endpoint_id)
            self._ui.notify(
                f"Removed {endpoint_label}. Future requests cannot use this endpoint.", markup=False
            )
            return True
        return False


def _provider_choice(provider: ProviderView, *, theme: TuiTheme = DEFAULT_TUI_THEME) -> Choice:
    return Choice(
        provider.provider_id,
        provider.display_name,
        enabled_state=provider.enabled,
        trailing=provider.provider_type,
        trailing_badge="Disabled"
        if not provider.enabled
        else "default"
        if provider.default
        else "",
    )


def _endpoint_choice(
    endpoint: ProviderEndpointView,
    *,
    available: bool,
    default: bool,
    selected: bool,
    theme: TuiTheme = DEFAULT_TUI_THEME,
) -> Choice:
    trailing = _endpoint_capabilities(endpoint)
    return Choice(
        endpoint.endpoint_id,
        endpoint.display_name or endpoint.model_id,
        trailing=theme.inline_separator.join(trailing),
        trailing_badge="default" if default else "",
        marker=theme.selected_choice_marker if selected else "",
        disabled=not available,
    )


def _provider_endpoint_choices(
    provider: ProviderView,
    endpoints: Sequence[ProviderEndpointView],
    *,
    selected_endpoint: str | None,
    include_add: bool,
    theme: TuiTheme = DEFAULT_TUI_THEME,
) -> tuple[Choice, ...]:
    choices = tuple(
        _endpoint_choice(
            endpoint,
            available=provider.enabled,
            default=_is_global_default_endpoint(provider, endpoint),
            selected=selected_endpoint == f"{provider.provider_id}/{endpoint.endpoint_id}",
            theme=theme,
        )
        for endpoint in endpoints
    )
    return (
        (*choices, Choice("add-endpoint", "+ endpoint", search_alias="Add endpoint"))
        if include_add
        else choices
    )


def _sorted_endpoints(
    endpoints: Sequence[ProviderEndpointView],
) -> tuple[ProviderEndpointView, ...]:
    return tuple(
        sorted(
            endpoints,
            key=lambda endpoint: (
                model_name_sort_key(endpoint.display_name, model_id=endpoint.model_id),
                endpoint.endpoint_id.casefold(),
            ),
            reverse=True,
        )
    )


def _endpoint_management_choices(
    provider: ProviderView, endpoint: ProviderEndpointView, *, theme: TuiTheme = DEFAULT_TUI_THEME
) -> tuple[Choice, ...]:
    choices = [Choice("edit", "Edit")]
    is_default = _is_global_default_endpoint(provider, endpoint)
    if not is_default:
        choices.append(Choice("use", "Set as default"))
    choices.append(
        Choice(
            "remove",
            "Delete",
            accent=None if is_default else theme.danger,
            disabled=is_default,
            destructive=not is_default,
        )
    )
    return tuple(choices)


def _endpoint_route_choice(
    provider: ProviderView,
    endpoint: ProviderEndpointView,
    *,
    default_endpoint: str | None,
    selected_endpoint: str | None,
    theme: TuiTheme = DEFAULT_TUI_THEME,
) -> Choice:
    choice = _endpoint_choice(
        endpoint,
        available=provider.enabled,
        default=default_endpoint == f"{provider.provider_id}/{endpoint.endpoint_id}",
        selected=selected_endpoint == f"{provider.provider_id}/{endpoint.endpoint_id}",
        theme=theme,
    )
    return Choice(
        f"{provider.provider_id}/{endpoint.endpoint_id}",
        choice.label,
        trailing=choice.trailing,
        trailing_badge=choice.trailing_badge,
        marker=choice.marker,
        group=provider.display_name,
        group_trailing="" if provider.enabled else "unavailable",
        disabled=choice.disabled,
    )


def _endpoint_capabilities(endpoint: ProviderEndpointView) -> tuple[str, ...]:
    return tuple(
        capability
        for capability, supported in (
            ("image", endpoint.supports_image_input),
            ("audio", endpoint.supports_audio_input),
            ("video", endpoint.supports_video_input),
            ("inline system", endpoint.supports_inline_system_messages),
            ("reasoning", endpoint.reasoning.capability.activation != "unsupported"),
        )
        if supported
    )


def _global_default_endpoint(providers: Sequence[ProviderView]) -> str | None:
    provider = next((candidate for candidate in providers if candidate.default), None)
    if provider is None or provider.default_endpoint is None:
        return None
    return f"{provider.provider_id}/{provider.default_endpoint}"


def _is_global_default_endpoint(provider: ProviderView, endpoint: ProviderEndpointView) -> bool:
    return provider.default and provider.default_endpoint == endpoint.endpoint_id


def _sorted_providers(providers: Sequence[ProviderView]) -> tuple[ProviderView, ...]:
    return tuple(
        sorted(
            providers,
            key=lambda provider: display_sort_key(
                provider.display_name, fallback=provider.provider_id
            ),
        )
    )


def _endpoint_routes(
    providers: Sequence[ProviderView],
) -> dict[str, tuple[ProviderView, ProviderEndpointView]]:
    return {
        f"{provider.provider_id}/{endpoint.endpoint_id}": (provider, endpoint)
        for provider in _sorted_providers(providers)
        for endpoint in _sorted_endpoints(provider.endpoints)
    }
