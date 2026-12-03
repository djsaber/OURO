from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol, cast

from pydantic import JsonValue

from ouro.application.contracts.plugin_configuration import (
    PluginConfigurationCandidate,
    PluginConfigurationPreview,
    PluginConfigurationResult,
    PluginConfigurationView,
    PluginCredentialSlotView,
)
from ouro.core.callbacks import run_blocking
from ouro.plugins.configuration.schema import ConfigurationIssue, ConfigurationSchema
from ouro.plugins.configuration.service import credential_binding_issues, declared_credential_slots
from ouro.plugins.credentials import PluginCredentialBinding
from ouro.plugins.installation.paths import PluginPackageError
from ouro.plugins.manifest import PluginStatus
from ouro.plugins.models import (
    InstalledPlugin,
    PluginAuditEvent,
    PluginConfigurationRevision,
    PluginDiagnostic,
    PluginRecord,
    PluginStateConflictError,
    PluginStateDocument,
    create_configuration_revision,
)


class ConfigurationStore(Protocol):
    def read_state(self) -> PluginStateDocument: ...

    def configuration_schema(self, installed: InstalledPlugin) -> ConfigurationSchema | None: ...

    def save_stored_configuration(
        self,
        plugin_id: str,
        package_digest: str,
        expected_revision_id: str,
        revision: PluginConfigurationRevision,
    ) -> None: ...

    def append_audit(self, event: PluginAuditEvent) -> None: ...


class ConfigurationPublisher(Protocol):
    async def publish_configuration(
        self,
        expected: PluginStateDocument,
        plugin_id: str,
        digest: str,
        revision: PluginConfigurationRevision,
        on_published: Callable[[], None],
    ) -> None: ...


class PluginConfigurationValidationError(PluginPackageError):
    def __init__(self, issues: tuple[ConfigurationIssue, ...]) -> None:
        self.issues = issues
        super().__init__(
            "invalid plugin configuration: " + "; ".join(issue.message for issue in issues)
        )


class PluginConfigurationConflictError(PluginStateConflictError):
    def __init__(self, candidate: PluginConfigurationCandidate, current_revision_id: str) -> None:
        self.plugin_id = candidate.plugin_id
        self.package_digest = candidate.package_digest
        self.expected_revision_id = candidate.expected_configuration_revision_id
        self.current_revision_id = current_revision_id
        super().__init__("Plugin configuration changed; refresh the target and review your draft.")


@dataclass(frozen=True)
class _ConfigurationTarget:
    record: PluginRecord
    installed: InstalledPlugin
    revision: PluginConfigurationRevision
    schema: ConfigurationSchema | None

    @property
    def selected(self) -> bool:
        return self.record.activation.selected_digest == self.installed.package_digest

    @property
    def change_scope(self) -> Literal["current_host", "stored"]:
        return (
            "current_host"
            if self.record.activation.is_enabled_for(self.installed.package_digest)
            else "stored"
        )

    @property
    def version(self) -> int | None:
        definition = self.installed.manifest.configuration
        return definition.version if definition is not None else None

    def issues(
        self, values: dict[str, object], refs: dict[str, PluginCredentialBinding]
    ) -> tuple[ConfigurationIssue, ...]:
        issues = credential_binding_issues(self.installed.manifest, refs)
        if self.schema is not None:
            return (*issues, *self.schema.validate(values))
        if values:
            return (
                *issues,
                ConfigurationIssue(
                    path="/values",
                    code="no_configuration_schema",
                    message="plugin without a configuration schema requires an empty configuration",
                ),
            )
        return issues

    def prepare_revision(
        self, draft: PluginConfigurationCandidate
    ) -> tuple[PluginConfigurationRevision, tuple[ConfigurationIssue, ...]]:
        if self.schema is not None:
            draft.values = cast(dict[str, JsonValue], self.schema.normalize(draft.values))
        values = cast(dict[str, object], draft.values)
        issues = self.issues(values, draft.credential_refs)
        revision = create_configuration_revision(
            values=values, credential_refs=draft.credential_refs, schema_version=self.version
        )
        return revision, issues


class PluginConfigurationService:
    """Save a package-bound draft or publish it to the active host."""

    def __init__(
        self,
        store: ConfigurationStore,
        publisher: ConfigurationPublisher | None,
        describe: Callable[[str], tuple[PluginStatus, list[PluginDiagnostic]]],
    ) -> None:
        self.store = store
        self.publisher = publisher
        self.describe = describe

    def view(self, plugin_id: str, package_digest: str | None = None) -> PluginConfigurationView:
        target = self._target(self.store.read_state(), plugin_id, package_digest)
        manifest = target.installed.manifest
        definition = manifest.configuration
        descriptions = definition.credentials if definition is not None else {}
        reasons = {
            slot: request.reason
            for request in manifest.permissions
            if request.id == "credentials.use"
            for slot in request.scopes
        }
        refs = dict(target.revision.credential_refs)
        values = target.revision.values_dict()
        issues = target.issues(values, refs)
        if target.revision.schema_version != target.version:
            issues = (
                *issues,
                ConfigurationIssue(
                    path="",
                    code="configuration_version",
                    message="Configuration version does not match the target package.",
                ),
            )
        slots = tuple(
            PluginCredentialSlotView(
                slot=slot,
                title=(descriptions[slot].title or slot) if slot in descriptions else slot,
                description=(descriptions[slot].description or reasons[slot])
                if slot in descriptions
                else reasons[slot],
                required=descriptions[slot].required if slot in descriptions else False,
                bound=slot in refs,
            )
            for slot in sorted(declared_credential_slots(manifest))
        )
        return PluginConfigurationView(
            plugin_id=plugin_id,
            name=manifest.name,
            package_digest=target.installed.package_digest,
            selected=target.selected,
            desired_enabled=target.record.activation.desired_enabled,
            configuration_supported=target.schema is not None or bool(slots),
            configuration_version=target.version,
            configuration_revision_id=target.revision.revision_id,
            schema_document=target.schema.document if target.schema is not None else None,
            values=cast(dict[str, JsonValue], values),
            credential_slots=slots,
            credential_refs=refs,
            issues=issues,
        )

    def preview(self, candidate: PluginConfigurationCandidate) -> PluginConfigurationPreview:
        candidate = PluginConfigurationCandidate.model_validate(
            candidate.model_dump(warnings=False)
        )
        expected = self.store.read_state()
        target = self._target(expected, candidate.plugin_id, candidate.package_digest)
        revision, issues = target.prepare_revision(candidate)
        if target.revision.revision_id != candidate.expected_configuration_revision_id:
            issues = (
                *issues,
                ConfigurationIssue(
                    path="/expected_configuration_revision_id",
                    code="configuration_conflict",
                    message=(
                        "Plugin configuration changed; refresh the target and review your draft."
                    ),
                ),
            )
        changed = revision.revision_id != target.revision.revision_id
        return PluginConfigurationPreview(
            candidate=candidate,
            valid=not issues,
            issues=issues,
            changed=changed,
            scope=target.change_scope if changed else "none",
        )

    async def apply(
        self, candidate: PluginConfigurationCandidate, *, request_id: str | None = None
    ) -> PluginConfigurationResult:
        candidate = PluginConfigurationCandidate.model_validate(
            candidate.model_dump(warnings=False)
        )
        target, revision, expected = await run_blocking(self._prepare_change, candidate)
        outcome: Literal["unchanged", "saved", "published"] = "unchanged"
        changed = revision.revision_id != target.revision.revision_id
        if changed:
            audit = PluginAuditEvent(
                action="configure",
                plugin_id=candidate.plugin_id,
                package_digest=candidate.package_digest,
                request_id=request_id,
            )
            if target.change_scope == "current_host":
                if self.publisher is None:
                    raise RuntimeError(
                        "Cannot apply configuration to an enabled selected plugin "
                        "without its runtime."
                    )

                def mark_published() -> None:
                    nonlocal outcome
                    outcome = "published"

                try:
                    await self.publisher.publish_configuration(
                        expected,
                        candidate.plugin_id,
                        candidate.package_digest,
                        revision,
                        mark_published,
                    )
                finally:
                    if outcome == "published":
                        await run_blocking(self.store.append_audit, audit)
            else:

                def save() -> None:
                    self.store.save_stored_configuration(
                        candidate.plugin_id,
                        candidate.package_digest,
                        candidate.expected_configuration_revision_id,
                        revision,
                    )
                    self.store.append_audit(audit)

                await run_blocking(save)
                outcome = "saved"
        status, diagnostics = await run_blocking(self.describe, candidate.plugin_id)
        return PluginConfigurationResult(
            plugin_id=candidate.plugin_id,
            package_digest=candidate.package_digest,
            configuration_revision_id=revision.revision_id,
            outcome=outcome,
            scope=target.change_scope if changed else "none",
            changed=changed,
            status=status,
            diagnostics=diagnostics,
        )

    def _prepare_change(
        self, candidate: PluginConfigurationCandidate
    ) -> tuple[_ConfigurationTarget, PluginConfigurationRevision, PluginStateDocument]:
        expected = self.store.read_state()
        target = self._target(expected, candidate.plugin_id, candidate.package_digest)
        if target.revision.revision_id != candidate.expected_configuration_revision_id:
            raise PluginConfigurationConflictError(candidate, target.revision.revision_id)
        revision, issues = target.prepare_revision(candidate)
        if issues:
            raise PluginConfigurationValidationError(issues)
        return target, revision, expected

    def _target(
        self, state: PluginStateDocument, plugin_id: str, digest: str | None
    ) -> _ConfigurationTarget:
        record = state.require_plugin(plugin_id)
        installed = record.selected() if digest is None else record.install_for(digest)
        if installed is None:
            raise ValueError("Plugin configuration target is not installed.")
        revision = record.activation.configuration_for(installed.package_digest)
        if revision is None:
            raise ValueError("Plugin configuration target has no revision.")
        schema = self.store.configuration_schema(installed)
        return _ConfigurationTarget(record, installed, revision, schema)
