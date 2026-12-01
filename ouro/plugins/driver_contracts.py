from __future__ import annotations

from collections.abc import Mapping

from ouro.core.run_drivers import RunDriverBinding
from ouro.plugins.dependencies import (
    BuiltinPluginContract,
    PluginLockGraph,
    builtin_desired_enabled,
    resolve_plugin_dependencies,
)
from ouro.plugins.models import (
    InstalledPlugin,
    PluginActivationState,
    PluginRecord,
    PluginStateDocument,
)


def available_driver_packages(
    binding: RunDriverBinding,
    current: PluginStateDocument,
    builtin_contracts: Mapping[str, BuiltinPluginContract],
) -> dict[str, InstalledPlugin]:
    """Check the saved releases, configuration revisions and current enablement."""

    if binding.implementation is None:
        raise ValueError("the native Run driver does not require plugin loading")
    packages = {}
    for implementation in binding.implementations:
        plugin_id = implementation.plugin_id
        record = current.plugins.get(plugin_id)
        if record is not None and plugin_id in builtin_contracts:
            raise ValueError(
                f"builtin plugin identity is also installed as a user plugin: {plugin_id}"
            )
        if implementation.plugin_class == "builtin":
            builtin = builtin_contracts.get(plugin_id)
            if builtin is None or builtin.release_id != implementation.release_id:
                raise ValueError(f"Run driver builtin contract is unavailable: {plugin_id}")
            if not builtin_desired_enabled(current, builtin):
                raise ValueError(f"Run driver implementation is disabled: {plugin_id}")
            continue
        if record is None or (installed := record.install_for(implementation.release_id)) is None:
            raise ValueError(f"Run driver package is unavailable: {plugin_id}")
        if not record.activation.desired_enabled:
            raise ValueError(f"Run driver implementation is disabled: {plugin_id}")
        if (
            implementation.configuration_revision_id
            not in record.activation.configuration_revisions
        ):
            raise ValueError(f"Run driver configuration revision is unavailable: {plugin_id}")
        packages[plugin_id] = installed
    return packages


def resolve_driver_contract(
    binding: RunDriverBinding,
    current: PluginStateDocument,
    builtin_contracts: Mapping[str, BuiltinPluginContract],
) -> tuple[PluginStateDocument, PluginLockGraph]:
    """Select only the original Driver closure for a private execution binding."""
    packages = available_driver_packages(binding, current, builtin_contracts)
    records = {}
    for implementation in binding.implementations:
        plugin_id = implementation.plugin_id
        if plugin_id not in packages:
            continue
        digest = implementation.release_id
        revision = implementation.configuration_revision_id
        records[plugin_id] = PluginRecord(
            plugin_id=plugin_id,
            installs=[packages[plugin_id]],
            activation=PluginActivationState(
                desired_enabled=True,
                selected_digest=digest,
                configuration_revision_by_digest={digest: revision},
                configuration_revisions={
                    revision: current.plugins[plugin_id].activation.configuration_revisions[
                        revision
                    ]
                },
            ),
        )
    state = current.model_copy(update={"plugins": records})
    assert binding.implementation is not None
    graph = resolve_plugin_dependencies(
        state, roots={binding.implementation.plugin_id}, builtin_contracts=builtin_contracts
    )
    if set(graph.activation_order) != {item.plugin_id for item in binding.implementations}:
        raise ValueError("Run driver dependency closure does not match its saved contract")
    return state, graph
