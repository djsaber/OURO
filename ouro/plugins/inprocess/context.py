"""Construct SDK contexts from explicit host capabilities."""

from __future__ import annotations

import inspect
import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from ouro.core.redaction import SensitiveValueRedactor
from ouro.plugins.configuration.values import freeze_configuration
from ouro.plugins.credentials import PluginCredentialBinding, resolve_credential_binding
from ouro.plugins.inprocess.contributions import adapt_sdk_contributions
from ouro.plugins.inprocess.loading import load_plugin_factory
from ouro.plugins.lifecycle.candidates import PluginRuntimeCandidate
from ouro.plugins.manifest import plugin_module_namespace
from ouro.plugins.models import PluginDiagnostic, PluginGenerationRecord
from ouro.plugins.resources import ScopedPluginDataStore
from ouro.sdk.plugins import v7 as sdk

if TYPE_CHECKING:
    from ouro.plugins.contributions.models import PluginContributions
    from ouro.plugins.lifecycle.generation import PluginGeneration
    from ouro.plugins.native_ports import PluginNativePorts


class BoundCredentialResolver:
    def __init__(
        self,
        bindings: dict[str, PluginCredentialBinding],
        resolve_reference: Callable[[str], str] | None,
        redactor: SensitiveValueRedactor,
    ) -> None:
        self._bindings = dict(bindings)
        self._resolve_reference = resolve_reference
        self._redactor = redactor

    def resolve(self, slot: str) -> str:
        try:
            reference = self._bindings[slot]
        except KeyError as exc:
            raise PermissionError(f"credential slot is not bound: {slot}") from exc
        try:
            value = resolve_credential_binding(reference, self._resolve_reference)
        except Exception:
            raise RuntimeError(f"credential slot cannot be resolved: {slot}") from None
        if not value:
            raise RuntimeError(f"credential slot cannot be resolved: {slot}")
        self._redactor.add(value)
        return value


class RedactedPluginLogger:
    def __init__(self, plugin_id: str, redactor: SensitiveValueRedactor) -> None:
        self._logger = logging.getLogger(f"ouro.plugin.{plugin_id}")
        self._redactor = redactor

    def debug(self, message: str, *args: object) -> None:
        self._log(logging.DEBUG, message, args)

    def info(self, message: str, *args: object) -> None:
        self._log(logging.INFO, message, args)

    def warning(self, message: str, *args: object) -> None:
        self._log(logging.WARNING, message, args)

    def error(self, message: str, *args: object) -> None:
        self._log(logging.ERROR, message, args)

    def _log(self, level: int, message: str, args: tuple[object, ...]) -> None:
        try:
            rendered = message % args if args else message
        except TypeError, ValueError:
            rendered = " ".join((message, *(str(item) for item in args)))
        self._logger.log(level, self._redactor.redact(rendered))


class PluginDiagnosticEmitter:
    def __init__(
        self,
        candidate: PluginRuntimeCandidate,
        generation: PluginGenerationRecord,
        sink: list[PluginDiagnostic],
        redactor: SensitiveValueRedactor,
    ) -> None:
        self.candidate = candidate
        self.generation = generation
        self.sink = sink
        self.redactor = redactor

    def emit(
        self,
        code: str,
        message: str,
        *,
        severity: str = "warning",
    ) -> None:
        normalized_severity = severity if severity in {"info", "warning", "error"} else "warning"
        self.sink.append(
            PluginDiagnostic(
                code=code,
                phase="runtime",
                severity=normalized_severity,  # type: ignore[arg-type]
                message=self.redactor.redact(message),
                plugin_id=self.candidate.plugin_id,
                version=self.candidate.version,
                plugin_class=self.candidate.plugin_class,
                release_id=self.candidate.release_id,
                package_digest=self.candidate.package_digest,
                generation_id=self.generation.generation_id,
            )
        )


async def prepare_inprocess_instance(
    active: PluginGeneration,
    package_root: Path,
    *,
    data_root: Path,
    artifact_root: Path,
    credentials: BoundCredentialResolver,
    permissions: frozenset[str],
    environment: sdk.PluginEnvironment,
    processes: sdk.PluginProcesses,
    native: PluginNativePorts,
    scheduler: sdk.PluginScheduler | None,
) -> PluginContributions:
    """Bind the SDK context and prepare the generation's contributions."""
    candidate = active.candidate
    generation = active.record
    factory = candidate.factory
    if factory is None:
        entrypoint = candidate.manifest.runtime.entrypoint
        assert entrypoint is not None
        factory, active.module = load_plugin_factory(
            package_root,
            entrypoint,
            module_namespace=plugin_module_namespace(candidate.manifest.namespace),
            generation_id=generation.generation_id,
        )
    active.data_store = ScopedPluginDataStore(data_root / candidate.plugin_id, read_only=True)
    context = sdk.PluginContext(
        identity=sdk.PluginIdentity(
            plugin_id=candidate.plugin_id,
            version=candidate.version,
            plugin_class=candidate.plugin_class,
            release_id=candidate.release_id,
            package_digest=candidate.package_digest,
            generation_id=generation.generation_id,
        ),
        provenance=sdk.PluginProvenanceSummary(
            source_kind=candidate.source_kind,
            public_source=candidate.public_source,
        ),
        configuration=freeze_configuration(candidate.configuration.values_dict()),
        data=active.data_store,
        credentials=credentials,
        tasks=active.tasks,
        logger=RedactedPluginLogger(candidate.plugin_id, active.redactor),
        diagnostics=PluginDiagnosticEmitter(
            candidate, generation, active.diagnostics, active.redactor
        ),
        permissions=permissions,
        artifact_root=str((artifact_root / candidate.plugin_id).resolve(strict=False)),
        environment=environment,
        services=active.services,
        processes=processes,
        models=native,
        tools=native,
        agents=sdk.RunAgents(native),
        tool_groups=active.tool_groups,
        scheduler=scheduler,
    )
    instance = factory(context)
    active.instance = await instance if inspect.isawaitable(instance) else instance
    for method in ("prepare", "start", "stop"):
        if not callable(getattr(active.instance, method, None)):
            raise TypeError(f"plugin instance does not implement {method}()")
    declared = await active.instance.prepare()
    if not isinstance(declared, sdk.ContributionSet):
        raise TypeError("plugin prepare() must return SDK ContributionSet")
    return adapt_sdk_contributions(declared, owner_id=candidate.plugin_id)
