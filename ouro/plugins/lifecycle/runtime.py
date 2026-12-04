from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from contextlib import AbstractContextManager, asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import partial
from typing import Any

from ouro.core.base import new_id
from ouro.core.callbacks import run_blocking
from ouro.core.cancellation import settle_owned_tasks
from ouro.core.compaction import CompactionStrategyRegistry
from ouro.core.context_providers import ContextProviderRegistry
from ouro.core.continuations import RunContinuationRegistry
from ouro.core.model_generation import ModelGenerationPort
from ouro.core.observers import Observation, ObserverRegistry
from ouro.core.plugin_tasks import PluginTaskTarget
from ouro.core.prompt_policies import PromptPolicyRegistry
from ouro.core.redaction import SensitiveValueRedactor, redact_text
from ouro.core.run_drivers import (
    DEFAULT_DRIVER_ID,
    RunDriverBinding,
    RunDriverContext,
    RunDriverRegistration,
)
from ouro.core.session_controller_registry import SessionController
from ouro.core.session_ports import SessionRepository
from ouro.core.system_prompts import SystemPromptRegistry
from ouro.core.task_ports import TaskServicePort
from ouro.core.tasks import AgentTaskTarget
from ouro.core.tool_policies import ToolPolicyRegistry
from ouro.core.turn_policies import TurnPolicyRegistry
from ouro.plugins.builtin import EMPTY_BUILTIN_PLUGIN_REGISTRY, BuiltinPluginRegistry
from ouro.plugins.catalog.bindings import gate_driver
from ouro.plugins.catalog.gates import GenerationGate, GenerationLease
from ouro.plugins.catalog.snapshot import (
    CatalogContributionError,
    ContributionBinding,
    ExtensionCatalog,
    ExtensionCatalogBase,
    ExtensionCatalogLease,
    build_extension_catalog,
)
from ouro.plugins.contributions.binding import bind_execution_contract
from ouro.plugins.contributions.models import (
    BackgroundServiceScope,
    ContributionOwner,
    PluginContributions,
    PreparedContributionSet,
)
from ouro.plugins.contributions.preparation import prepare_contributions
from ouro.plugins.dependencies import (
    LockedPluginDependency,
    PluginDependencyError,
    PluginLockGraph,
    builtin_desired_enabled,
    desired_dependant_closure,
    plan_desired_plugin_activation,
    require_no_active_dependents,
    resolve_plugin_dependencies,
)
from ouro.plugins.driver_contracts import available_driver_packages, resolve_driver_contract
from ouro.plugins.environment import PluginEnvironmentService
from ouro.plugins.execution_contracts import (
    build_execution_contract_hash,
)
from ouro.plugins.implementation_contracts import plugin_implementation
from ouro.plugins.inprocess.context import BoundCredentialResolver, prepare_inprocess_instance
from ouro.plugins.installation.package import validate_manifest_compatibility
from ouro.plugins.installation.store import PluginPackageStore
from ouro.plugins.instructions import AgentInstructionLoader
from ouro.plugins.lifecycle.candidates import PluginRuntimeCandidate
from ouro.plugins.lifecycle.generation import PluginGeneration, revoke_dependent_generations
from ouro.plugins.lifecycle.generation_resources import GenerationResourceRequest
from ouro.plugins.lifecycle.readiness import plugin_install_readiness
from ouro.plugins.lifecycle.resource_preparation import prepare_generation_resources
from ouro.plugins.manifest import PLUGIN_API_VERSION
from ouro.plugins.models import (
    BuiltinPluginActivationOverride,
    PluginAuditEvent,
    PluginConfigurationRevision,
    PluginDiagnostic,
    PluginGenerationRecord,
    PluginStateConflictError,
    PluginStateDocument,
    PluginStatus,
)
from ouro.plugins.native_ports import PluginNativePorts
from ouro.plugins.processes import PluginProcessService
from ouro.plugins.providers import ProviderBinding
from ouro.plugins.registry import PluginCommandRegistry
from ouro.plugins.resources import OwnedTaskGroup
from ouro.plugins.run_drivers import run_driver_invocation
from ouro.plugins.scheduling import NativePluginScheduler
from ouro.plugins.services import ServiceEndpoint
from ouro.plugins.tasks import PluginTaskBinding, bind_plugin_task
from ouro.plugins.tool_groups import PluginToolGroups, ToolGroupVersion
from ouro.plugins.worker.instance import WorkerPluginInstance
from ouro.sdk.plugins.v8 import StopReason
from ouro.skills import SkillMetadata
from ouro.tools.registry import ToolRegistry

type ReleasePluginControls = Callable[[str, tuple[SessionController, ...]], Awaitable[int]]


class PluginGenerationStartError(RuntimeError):
    pass


class PluginCandidateBuildError(RuntimeError):
    def __init__(self, plugin_id: str, cause: Exception) -> None:
        super().__init__(f"candidate generation failed for {plugin_id}: {cause}")
        self.plugin_id = plugin_id
        self.cause = cause


@dataclass
class _LifecycleAdmission:
    catalog: ExtensionCatalog | None


@dataclass(frozen=True)
class _ControlRelease:
    package_digest: str | None
    callback: ReleasePluginControls
    task: asyncio.Task[None]


class PluginRuntimeResource:
    """Own activated plugin generations and their complete shutdown boundary."""

    def __init__(
        self,
        store: PluginPackageStore,
        *,
        tools: ToolRegistry,
        observers: ObserverRegistry,
        context_providers: ContextProviderRegistry | None = None,
        system_prompt_providers: SystemPromptRegistry | None = None,
        commands: PluginCommandRegistry | None = None,
        compaction: CompactionStrategyRegistry | None = None,
        continuations: RunContinuationRegistry | None = None,
        prompt_policies: PromptPolicyRegistry | None = None,
        turn_policies: TurnPolicyRegistry | None = None,
        tool_policies: ToolPolicyRegistry | None = None,
        credential_resolver=None,
        stop_timeout_seconds: float = 5.0,
        builtin_plugins: BuiltinPluginRegistry = EMPTY_BUILTIN_PLUGIN_REGISTRY,
        base_skills: tuple[SkillMetadata, ...] = (),
        session_repository: SessionRepository | None = None,
    ) -> None:
        self.store = store
        self.tools = tools
        self.observers = observers
        self.context_providers = context_providers or ContextProviderRegistry()
        self.system_prompt_providers = system_prompt_providers or SystemPromptRegistry()
        self.commands = commands
        self.compaction = compaction
        self.continuations = continuations
        self.prompt_policies = prompt_policies
        self.turn_policies = turn_policies
        self.tool_policies = tool_policies
        self.credential_resolver = credential_resolver
        self.stop_timeout_seconds = stop_timeout_seconds
        self.builtin_plugins = builtin_plugins
        self.builtin_contracts = builtin_plugins.contracts
        self.base_skills = tuple(skill.model_copy(deep=True) for skill in base_skills)
        self.session_repository = session_repository
        self._task_service: TaskServicePort | None = None
        self._model_generation: ModelGenerationPort | None = None
        self._instruction_loader = AgentInstructionLoader(ouro_home=store.home)
        self._active: dict[str, PluginGeneration] = {}
        self._retired: dict[str, PluginGeneration] = {}
        self._failed: dict[str, str] = {}
        self._diagnostics: list[PluginDiagnostic] = []
        self._mutation_lock = asyncio.Lock()
        self._catalog_pointer_lock = threading.Lock()
        self._catalog_base: ExtensionCatalogBase | None = None
        self._current_catalog: ExtensionCatalog | None = None
        self._retirement_tasks: set[asyncio.Task[None]] = set()
        self._control_releases: dict[str, _ControlRelease] = {}
        self._started = False
        self._closed = False
        self._close_task: asyncio.Task[None] | None = None
        self._observed_state_stamp: tuple[int, int, int] | None = None
        self._home_services_owner = False
        self._lifecycle_admission: ContextVar[_LifecycleAdmission | None] = ContextVar(
            "ouro_lifecycle_admission", default=None
        )

    @contextmanager
    def _admit_lifecycle_callbacks(self) -> Generator[None]:
        """Nested operations use the directory already committed by this lifecycle."""
        admission = _LifecycleAdmission(self.catalog())
        token = self._lifecycle_admission.set(admission)
        try:
            yield
        finally:
            admission.catalog = None
            self._lifecycle_admission.reset(token)

    def driver_scope(self, context: RunDriverContext) -> AbstractContextManager[object]:
        return run_driver_invocation(DEFAULT_DRIVER_ID, context)

    async def bind_provider(self, protocol: str) -> ProviderBinding:
        admission = self._lifecycle_admission.get()
        if admission is not None and admission.catalog is not None:
            return admission.catalog.bind_provider(protocol)
        await self.synchronize()
        return self.catalog().bind_provider(protocol)

    async def start(self) -> None:
        async with self._mutation_lock:
            if self._closed:
                raise RuntimeError("plugin runtime is closed")
            if self._started:
                return
            self._ensure_catalog()
            state_stamp = self.store.state_stamp()
            recovery = await run_blocking(self.store.recover_state)
            self._started = True
            if recovery.quarantine_path is not None:
                self._diagnostics.append(
                    PluginDiagnostic(
                        code="plugin_state_reset",
                        phase="startup",
                        message=(
                            "plugin state was unreadable and has been quarantined: "
                            f"{redact_text(recovery.error or 'unknown error')}"
                        ),
                        suggested_action=(
                            f"Inspect {recovery.quarantine_path} and reinstall any plugin "
                            "that should be active."
                        ),
                    )
                )
                await run_blocking(
                    self.store.append_audit,
                    PluginAuditEvent(
                        action="state_reset",
                        detail=(
                            "unreadable plugin state quarantined to "
                            f"{recovery.quarantine_path.name}"
                        ),
                    ),
                )
            state = recovery.state
            plan = plan_desired_plugin_activation(state, builtin_contracts=self.builtin_contracts)
            eligible: set[str] = set()
            for node in plan.graph.nodes:
                if (
                    set(node.dependencies) <= eligible
                    and self._candidate_readiness(state, node.plugin_id) == "ready"
                ):
                    eligible.add(node.plugin_id)
            graph = PluginLockGraph(
                tuple(node for node in plan.graph.nodes if node.plugin_id in eligible)
            )
            try:
                if eligible - self._active.keys():
                    await self._transition_state_locked(
                        expected=state,
                        candidate_state=state,
                        rebuild_ids=eligible - self._active.keys(),
                        graph=graph,
                        startup=True,
                        reason="activate",
                    )
            except Exception as exc:  # noqa: BLE001 - startup can expose a usable empty catalog.
                self._diagnostics.append(
                    PluginDiagnostic(
                        code="plugin_startup_failed",
                        phase="startup",
                        message=f"{type(exc).__name__}: {redact_text(str(exc))}",
                        suggested_action="Review plugin diagnostics and retry activation.",
                    )
                )

            self._observed_state_stamp = state_stamp

    async def start_home_services(self) -> None:
        """Start home-scoped work only while the caller holds the scheduler lock."""

        async with self._mutation_lock:
            if self._closed:
                raise RuntimeError("plugin runtime is closed")
            if self._home_services_owner:
                return
            self._home_services_owner = True
            for generation in self._active.values():
                await self._start_generation_services(generation, scopes=frozenset({"home"}))

    async def stop_home_services(self) -> None:
        """Settle singleton work before the scheduler releases its home lock."""

        async with self._mutation_lock:
            self._home_services_owner = False
            errors: list[Exception] = []
            generations = (*self._active.values(), *self._retired.values())
            for generation in reversed(generations):
                try:
                    with self._admit_lifecycle_callbacks():
                        await generation.stop_services(scopes=frozenset({"home"}))
                except Exception as exc:
                    generation.record.status = "degraded"
                    generation.diagnostics.append(
                        PluginDiagnostic(
                            code="plugin_background_service_stop_failed",
                            phase="background",
                            message=generation.describe_error(exc),
                            plugin_id=generation.candidate.plugin_id,
                            generation_id=generation.record.generation_id,
                            suggested_action="Resolve service cleanup before ownership transfer.",
                        )
                    )
                    errors.append(exc)
            if errors:
                raise ExceptionGroup("home-scoped plugin services have not stopped", errors)

    async def synchronize(self) -> None:
        """Apply shared intent at an admission boundary without polling each plugin."""

        if self._closed:
            raise RuntimeError("plugin runtime is closed")
        stamp = await run_blocking(self.store.state_stamp)
        if stamp == self._observed_state_stamp:
            return
        async with self._mutation_lock:
            if self._closed:
                raise RuntimeError("plugin runtime is closed")
            stamp = await run_blocking(self.store.state_stamp)
            if stamp == self._observed_state_stamp:
                return
            state = await run_blocking(self.store.read_state)
            plan = plan_desired_plugin_activation(state, builtin_contracts=self.builtin_contracts)
            eligible: set[str] = set()
            changed: set[str] = set()
            for node in plan.graph.nodes:
                if self._candidate_readiness(state, node.plugin_id) != "ready":
                    continue
                if not set(node.dependencies) <= eligible:
                    continue
                eligible.add(node.plugin_id)
                candidate = self._runtime_candidate(state, node.plugin_id)
                active = self._active.get(node.plugin_id)
                if active is None or (
                    active.candidate.release_id != candidate.release_id
                    or active.candidate.configuration != candidate.configuration
                ):
                    changed.add(node.plugin_id)
            owned_ids = {*self._active, *(g.candidate.plugin_id for g in self._retired.values())}
            removed = owned_ids - eligible
            if removed:
                await self._transition_state_locked(
                    expected=state,
                    candidate_state=state,
                    remove_ids=removed,
                    close_gate_ids=removed,
                    reason="disable",
                )
            rebuild = (
                desired_dependant_closure(state, changed, builtin_contracts=self.builtin_contracts)
                & eligible
            )
            waiting_cleanup = {
                plugin_id for plugin_id in rebuild if self._cleanup_status(plugin_id) is not None
            }
            rebuild -= desired_dependant_closure(
                state, waiting_cleanup, builtin_contracts=self.builtin_contracts
            )
            while rebuild:
                try:
                    await self._transition_state_locked(
                        expected=state,
                        candidate_state=state,
                        rebuild_ids=rebuild,
                        reason="restart",
                    )
                except PluginCandidateBuildError as exc:
                    await self._record_failure(
                        self._runtime_candidate(state, exc.plugin_id), "synchronize", exc.cause
                    )
                    rebuild -= desired_dependant_closure(
                        state, {exc.plugin_id}, builtin_contracts=self.builtin_contracts
                    )
                else:
                    break
            # Keep the stamp from before the read. A concurrent replacement is
            # observed at the next boundary, even when it races with publication.
            if not any(self._cleanup_status(item) == "stopping" for item in waiting_cleanup):
                self._observed_state_stamp = stamp

    async def activate(self, plugin_id: str) -> PluginStatus:
        async with self._mutation_lock:
            self._ensure_catalog()
            expected = await run_blocking(self.store.read_state)
            candidate = self._runtime_candidate(expected, plugin_id)
            if self._cleanup_status(plugin_id) == "failed":
                return "failed"
            status = self.status(plugin_id, state=expected)
            if plugin_id in self._active:
                status = "ready"
            if status == "failed" and self._failed.get(plugin_id) == candidate.release_id:
                self._failed.pop(plugin_id, None)
                status = self.status(plugin_id, state=expected)
            if status not in {"ready", "active"}:
                return status
            try:
                affected = desired_dependant_closure(
                    expected,
                    {plugin_id},
                    builtin_contracts=self.builtin_contracts,
                )
                affected_graph = self._resolve_dependencies(expected, roots=affected)
                rebuild_ids = {
                    node.plugin_id
                    for node in affected_graph.nodes
                    if node.plugin_id in affected or node.plugin_id not in self._active
                }
                await self._transition_state_locked(
                    expected=expected,
                    candidate_state=expected,
                    rebuild_ids=rebuild_ids,
                    graph=affected_graph if rebuild_ids == affected else None,
                    reason="restart" if plugin_id in self._active else "activate",
                )
            except PluginCandidateBuildError as exc:
                failed = self._runtime_candidate(expected, exc.plugin_id)
                await self._record_failure(failed, "activation", exc.cause)
                return await self._current_status(plugin_id)
            except Exception as exc:
                await self._record_failure(candidate, "activation", exc)
                return "failed"
            return self.status(plugin_id, state=expected)

    async def disable(
        self,
        plugin_id: str,
        *,
        wait: bool = True,
        release_controls: ReleasePluginControls | None = None,
        selected_digest: str | None = None,
    ) -> PluginStatus:
        async with self._mutation_lock:
            expected = await run_blocking(self.store.read_state)
            candidate_definition = self._runtime_candidate(expected, plugin_id)
            if (
                selected_digest is not None
                and candidate_definition.package_digest != selected_digest
            ):
                raise PluginStateConflictError(
                    f"selected install changed before removal: {plugin_id}"
                )
            require_no_active_dependents(
                expected, plugin_id, builtin_contracts=self.builtin_contracts
            )
            candidate = self._with_desired_enabled(expected, (plugin_id,), False)
            await self._transition_state_locked(
                expected=expected,
                candidate_state=candidate,
                remove_ids={plugin_id},
                close_gate_ids={plugin_id},
                disable_request=(candidate_definition, release_controls),
                reason="disable",
            )
            await run_blocking(
                self.store.append_audit,
                PluginAuditEvent(
                    action="disable",
                    plugin_id=plugin_id,
                    package_digest=candidate_definition.package_digest,
                    metadata={
                        "plugin_class": candidate_definition.plugin_class,
                        "release_id": candidate_definition.release_id,
                    },
                ),
            )
        return (
            await self.wait_stopped(plugin_id) if wait else self.status(plugin_id, state=candidate)
        )

    async def wait_stopped(self, plugin_id: str) -> PluginStatus:
        """Wait within the local shutdown budget without abandoning cleanup."""

        tasks = [
            generation.cleanup
            for generation in self._retired.values()
            if generation.candidate.plugin_id == plugin_id and generation.cleanup is not None
        ]
        if release := self._control_releases.get(plugin_id):
            tasks.append(release.task)
        if tasks:
            await asyncio.wait(tasks, timeout=self.stop_timeout_seconds)
        return await self._current_status(plugin_id)

    def _cleanup_status(self, plugin_id: str) -> PluginStatus | None:
        if release := self._control_releases.get(plugin_id):
            if not release.task.done():
                return "stopping"
            if release.task.cancelled() or release.task.exception() is not None:
                return "failed"
        generations = [
            generation
            for generation in tuple(self._retired.values())
            if generation.candidate.plugin_id == plugin_id
        ]
        if any(generation.cleanup_error is not None for generation in generations):
            return "failed"
        if any(not generation.gate.is_open for generation in generations):
            return "stopping"
        return None

    async def enable(self, plugin_id: str) -> PluginStatus:
        async with self._mutation_lock:
            if self._closed:
                raise RuntimeError("plugin runtime is closed")
            cleanup_status = self._cleanup_status(plugin_id)
            if cleanup_status is not None:
                return cleanup_status
            expected = await run_blocking(self.store.read_state)
            root_candidate = self._runtime_candidate(expected, plugin_id)
            affected = desired_dependant_closure(
                expected,
                {plugin_id},
                builtin_contracts=self.builtin_contracts,
            )
            if self._desired_enabled(expected, plugin_id) and all(
                affected_id in self._active for affected_id in affected
            ):
                return self.status(plugin_id, state=expected)
            try:
                graph = self._resolve_dependencies(expected, roots=affected)
            except PluginDependencyError:
                candidate = self._with_desired_enabled(expected, (plugin_id,), True)
                committed = await run_blocking(
                    self.store.commit_candidate_state, expected, candidate
                )
                return self.status(plugin_id, state=committed)
            candidate = self._with_desired_enabled(expected, graph.activation_order, True)
            try:
                committed = await run_blocking(
                    self.store.commit_candidate_state, expected, candidate
                )
                readiness = {
                    node.plugin_id: self._candidate_readiness(committed, node.plugin_id)
                    for node in graph.nodes
                }
                if any(status != "ready" for status in readiness.values()):
                    target_status = readiness[plugin_id]
                    if target_status != "ready":
                        return target_status
                    return self.status(plugin_id, state=committed)
                rebuild_ids = {
                    node.plugin_id for node in graph.nodes if node.plugin_id not in self._active
                }
                await self._transition_state_locked(
                    expected=committed,
                    candidate_state=committed,
                    rebuild_ids=rebuild_ids,
                    graph=graph if rebuild_ids == affected else None,
                    reason="activate",
                )
            except PluginCandidateBuildError as exc:
                failed = self._runtime_candidate(committed, exc.plugin_id)
                await self._record_failure(failed, "activation", exc.cause)
            except Exception as exc:
                await self._record_failure(root_candidate, "activation", exc)
            else:
                return self.status(plugin_id, state=committed)
            return await self._current_status(plugin_id)

    async def restart(self, plugin_id: str) -> PluginStatus:
        state = await run_blocking(self.store.read_state)
        self._runtime_candidate(state, plugin_id)
        if not self._desired_enabled(state, plugin_id):
            return "disabled"
        return await self.activate(plugin_id)

    async def publish_configuration(
        self,
        expected: PluginStateDocument,
        plugin_id: str,
        digest: str,
        revision: PluginConfigurationRevision,
        on_published: Callable[[], None],
    ) -> None:
        record = expected.require_plugin(plugin_id)
        activation = record.activation.model_copy(deep=True)
        activation.set_configuration(digest, revision)
        candidate = expected.model_copy(
            update={
                "plugins": {
                    **expected.plugins,
                    plugin_id: record.model_copy(update={"activation": activation}),
                }
            }
        )
        await self.apply_candidate_state(
            expected=expected,
            candidate=candidate,
            roots={plugin_id},
            reason="configure",
            on_published=on_published,
        )

    async def apply_candidate_state(
        self,
        *,
        expected: PluginStateDocument,
        candidate: PluginStateDocument,
        roots: set[str],
        reason: str,
        cascade_dependants: bool = True,
        remove_ids: set[str] | None = None,
        close_gate_ids: set[str] | None = None,
        on_published: Callable[[], None] | None = None,
    ) -> None:
        """Build and publish a state-changing activation candidate transactionally."""

        async with self._mutation_lock:
            rebuild_ids = set(roots)
            if cascade_dependants:
                rebuild_ids = desired_dependant_closure(
                    candidate,
                    rebuild_ids,
                    builtin_contracts=self.builtin_contracts,
                )
            rebuild_ids = {
                plugin_id
                for plugin_id in rebuild_ids
                if self._desired_enabled(candidate, plugin_id)
            }
            # Reject an incompatible selection before recording candidate startup failures.
            graph = (
                self._resolve_dependencies(candidate, roots=rebuild_ids)
                if reason == "select" and rebuild_ids
                else None
            )
            try:
                await self._transition_state_locked(
                    expected=expected,
                    candidate_state=candidate,
                    rebuild_ids=rebuild_ids,
                    graph=graph,
                    remove_ids=remove_ids or set(),
                    close_gate_ids=close_gate_ids or set(),
                    reason=reason,
                    on_published=on_published,
                )
            except Exception as exc:
                failure_id = exc.plugin_id if isinstance(exc, PluginCandidateBuildError) else None
                root = failure_id or next(iter(sorted(roots)))
                failed = self._runtime_candidate(candidate, root)
                cause = exc.cause if isinstance(exc, PluginCandidateBuildError) else exc
                await self._record_failure(failed, reason, cause)
                raise

    def bind_task_service(self, service: TaskServicePort) -> None:
        if self._active or self._started:
            raise RuntimeError("Bind the task service before starting plugins")
        self._task_service = service

    def bind_model_generation(self, service: ModelGenerationPort) -> None:
        if self._active or self._started:
            raise RuntimeError("Bind model generation before starting plugins")
        self._model_generation = service

    async def bind_task(self, target: PluginTaskTarget) -> PluginTaskBinding:
        if self._closed:
            raise RuntimeError("plugin runtime is closed")
        generation = self._active.get(target.plugin_id)
        if generation is None:
            raise ValueError(f"Plugin task provider is unavailable: {target.plugin_id}")
        return bind_plugin_task(generation, target)

    def task_owner_available(self, owner_id: str) -> bool:
        generation = self._active.get(owner_id)
        return not self._closed and generation is not None and generation.gate.is_open

    def require_task_owner(self, owner_id: str, target: AgentTaskTarget | PluginTaskTarget) -> None:
        if not self.task_owner_available(owner_id):
            raise ValueError(f"Task owner is unavailable: {owner_id}")
        manifest = self._active[owner_id].candidate.manifest
        permissions = {item.id for item in manifest.permissions}
        required = (
            {"background.run", "sessions.write"}
            if isinstance(target, AgentTaskTarget)
            else {"background.run"}
        )
        if not required.issubset(permissions):
            raise PermissionError(f"Task owner requires permissions: {', '.join(sorted(required))}")
        if isinstance(target, PluginTaskTarget) and target.plugin_id not in {
            owner_id,
            *(item.plugin_id for item in manifest.dependencies.plugins),
        }:
            raise PermissionError(
                "Scheduled service must belong to the task owner or its declared dependency"
            )

    def bind_observers(
        self, observation: Observation, *, active_controller_ids: Callable[[], set[str]]
    ) -> ContributionBinding[ObserverRegistry]:
        return self.catalog().bind_observers(
            observation, active_controller_ids=active_controller_ids
        )

    def snapshot(self) -> ExtensionCatalogLease:
        if self._closed:
            raise RuntimeError("plugin runtime is closed")
        self._ensure_catalog()
        with self._catalog_pointer_lock:
            assert self._current_catalog is not None
            return self._current_catalog.acquire()

    def catalog(self) -> ExtensionCatalog:
        """Read the current directory; execution must acquire its own binding."""

        if self._closed:
            raise RuntimeError("plugin runtime is closed")
        return self._ensure_catalog()

    @asynccontextmanager
    async def bind_driver(
        self, expected: RunDriverBinding
    ) -> AsyncGenerator[ContributionBinding[RunDriverRegistration]]:
        """Own the exact Driver implementation only while it executes accepted work."""

        await self.synchronize()
        generations: tuple[PluginGeneration, ...] = ()
        async with self._mutation_lock:
            try:
                binding = self.catalog().bind_driver(expected.driver_id, expected=expected)
            except ValueError:
                binding, generations = await self._load_driver_contract(expected)
        try:
            yield binding
        finally:
            binding.close()
            cleanup = [
                item.cleanup
                for item in generations
                if item.retiring and item.lease_count == 0 and item.cleanup is not None
            ]
            if cleanup:
                await asyncio.wait(cleanup, timeout=self.stop_timeout_seconds)

    def select_driver(self, driver_id: str) -> RunDriverBinding:
        """Capture a durable implementation identity when new work is accepted."""

        if driver_id == DEFAULT_DRIVER_ID:
            return RunDriverBinding()
        return self.catalog().driver_binding(driver_id)

    async def _load_driver_contract(
        self, expected: RunDriverBinding
    ) -> tuple[ContributionBinding[RunDriverRegistration], tuple[PluginGeneration, ...]]:
        current = await run_blocking(self.store.read_state)
        state, graph = resolve_driver_contract(expected, current, self.builtin_contracts)
        graph_nodes = {node.plugin_id: node for node in graph.nodes}
        implementations = {item.plugin_id: item for item in expected.implementations}
        generations: dict[str, PluginGeneration] = {}
        created: list[PluginGeneration] = []
        leases: list[GenerationLease] = []
        available: dict[str, list[PluginGeneration]] = {}
        for item in (*self._active.values(), *self._retired.values()):
            available.setdefault(item.record.plugin_id, []).append(item)
        try:
            for node in graph.nodes:
                implementation = implementations[node.plugin_id]
                generation = next(
                    (
                        item
                        for item in available.get(node.plugin_id, ())
                        if item.gate.is_open
                        and (not item.retiring or item.lease_count > 0)
                        and plugin_implementation(item.record) == implementation
                        and all(
                            dependency is generations[dependency.record.plugin_id]
                            for dependency in item.dependencies
                        )
                    ),
                    None,
                )
                if generation is None:
                    stopping = [
                        item.cleanup
                        for item in self._retired.values()
                        if item.record.plugin_id == node.plugin_id
                        and (not item.gate.is_open or item.lease_count == 0)
                        and item.cleanup is not None
                    ]
                    if stopping:
                        await asyncio.wait(stopping, timeout=self.stop_timeout_seconds)
                    if self._cleanup_status(node.plugin_id) is not None:
                        raise PluginGenerationStartError(
                            f"plugin resources have not stopped: {node.plugin_id}"
                        )
                    generation = await self._prepare_generation(
                        state, node, graph_nodes, generations, set()
                    )
                    created.append(generation)
                    if plugin_implementation(generation.record) != implementation:
                        raise ValueError(
                            f"Run driver execution contract is unavailable: {node.plugin_id}"
                        )
                generations[node.plugin_id] = generation
                leases.append(generation.acquire())

            assert expected.implementation is not None
            owner = generations[expected.implementation.plugin_id]
            driver = next(
                (
                    item
                    for item in owner.contributions.run_drivers
                    if item.canonical_id == expected.driver_id
                ),
                None,
            )
            if driver is None:
                raise ValueError(f"Run driver contract is unavailable: {expected.driver_id}")
            driver = replace(
                gate_driver(driver, owner.gate),
                implementation=expected.implementation,
                dependencies=expected.dependencies,
            )
            latest = await run_blocking(self.store.read_state)
            try:
                packages = available_driver_packages(expected, latest, self.builtin_contracts)
            except ValueError as exc:
                raise PluginStateConflictError(str(exc)) from exc
            if self._closed or any(
                package.manifest != state.plugins[plugin_id].installs[0].manifest
                for plugin_id, package in packages.items()
            ):
                raise PluginStateConflictError("plugin state changed while loading a Run driver")
            created_ids = {item.record.generation_id for item in created}
            if any(
                item.record.status not in {"active", "degraded"}
                or (not item.gate.is_open and item.record.generation_id not in created_ids)
                for item in generations.values()
            ):
                raise PluginGenerationStartError("Run driver implementation stopped while loading")
            for generation in created:
                if generation.data_store is not None:
                    generation.data_store.activate()
                generation.tasks.activate()
                generation.gate.open()
                self._schedule_retirement(generation, reason="restart")
            return ContributionBinding(driver, tuple(leases)), tuple(generations.values())
        except BaseException:
            for lease in reversed(leases):
                lease.close()
            await self._discard_candidates(tuple(reversed(created)))
            raise

    async def replace_base_skills(self, skills: tuple[SkillMetadata, ...]) -> None:
        """Publish a new Host Skill baseline for future Catalog leases.

        Check active plugin Skill contributions before moving the Catalog pointer.
        Existing leases retain their metadata and executable bindings.
        """

        if not self._closed and skills == self.base_skills:
            return
        try:
            await self._publish_base_skills(skills)
        except CatalogContributionError:
            # Another Host may already have disabled the plugin that owns the name.
            previous = self._current_catalog
            await self.synchronize()
            if self._current_catalog is previous:
                raise
            await self._publish_base_skills(skills)

    async def _publish_base_skills(self, skills: tuple[SkillMetadata, ...]) -> None:
        async with self._mutation_lock:
            if self._closed:
                raise RuntimeError("plugin runtime is closed")
            if skills == self.base_skills:
                return
            candidate_skills = tuple(skill.model_copy(deep=True) for skill in skills)
            self._ensure_catalog()
            with self._catalog_pointer_lock:
                assert self._catalog_base is not None
                assert self._current_catalog is not None
                catalog_base = replace(self._catalog_base, skills=candidate_skills)
                catalog = self._current_catalog.with_base_skills(self._catalog_base, catalog_base)
                self._catalog_base = catalog_base
                self.base_skills = candidate_skills
                self._current_catalog = catalog

    async def _current_status(self, plugin_id: str) -> PluginStatus:
        state = await run_blocking(self.store.read_state)
        return self.status(plugin_id, state=state)

    def status(self, plugin_id: str, *, state: PluginStateDocument | None = None) -> PluginStatus:
        if state is None:
            state = self.store.read_state()
        definition = self.builtin_plugins.get(plugin_id)
        if definition is None:
            installed = state.require_plugin(plugin_id).selected()
            if installed is None:
                return "invalid"
            release_id = installed.package_digest
        else:
            release_id = definition.release_id
        active = self._active.get(plugin_id)
        if active is not None:
            if _worker_unavailable(active):
                return "failed"
            return active.record.status
        cleanup_status = self._cleanup_status(plugin_id)
        if cleanup_status is not None:
            return cleanup_status
        if self._failed.get(plugin_id) == release_id:
            return "failed"
        readiness = self._candidate_readiness(state, plugin_id)
        if readiness != "ready":
            return readiness
        try:
            blockers = self._dependency_blockers(state, plugin_id)
        except PluginDependencyError:
            return "incompatible"
        return "blocked" if blockers else "ready"

    def has_resources(self, plugin_id: str, *, package_digest: str | None = None) -> bool:
        """Include retired and failed owners when deciding whether files may be removed."""

        release = self._control_releases.get(plugin_id)
        if release is not None and (
            package_digest is None or package_digest == release.package_digest
        ):
            return True
        return any(
            generation.candidate.plugin_id == plugin_id
            and (package_digest is None or generation.candidate.package_digest == package_digest)
            for generations in (self._active.values(), self._retired.values())
            for generation in generations
        )

    def diagnostics(
        self, plugin_id: str | None = None, *, state: PluginStateDocument | None = None
    ) -> list[PluginDiagnostic]:
        values = [
            *self._diagnostics,
            *(
                diagnostic
                for generation in [*self._active.values(), *self._retired.values()]
                for diagnostic in generation.diagnostics
            ),
        ]
        if state is None:
            state = self.store.read_state()
        observed_ids = (
            [plugin_id]
            if plugin_id is not None
            else sorted({*state.plugins, *self.builtin_plugins.plugin_ids})
        )
        for observed_id in observed_ids:
            diagnostic = self._dependency_diagnostic(state, observed_id)
            if diagnostic is not None:
                values.append(diagnostic)
        if plugin_id is not None:
            values = [item for item in values if item.plugin_id == plugin_id]
        unique: dict[tuple[str, str | None, str], PluginDiagnostic] = {}
        for item in values:
            unique[(item.code, item.plugin_id, item.message)] = item
        return list(unique.values())

    async def close(self) -> None:
        if self._close_task is not None and self._close_task.done():
            if self._close_task.cancelled() or self._close_task.exception() is not None:
                self._close_task = None
        if self._close_task is None:
            self._closed = True
            self._close_task = asyncio.create_task(self._close(), name="ouro-plugin-shutdown")
        await asyncio.shield(self._close_task)

    async def _close(self) -> None:
        async with self._mutation_lock:
            catalog = self._ensure_catalog()
            generations = [
                *(self._active[record.plugin_id] for record in catalog.generations),
                *self._retired.values(),
            ]
            for generation in generations:
                generation.revoke(cancel=True)
                generation.retiring = True
                self._retired[generation.record.generation_id] = generation
            self._active.clear()
            self._publish_catalog(self._build_catalog({}))
            for plugin_id, release in tuple(self._control_releases.items()):
                if release.task.done() and (
                    release.task.cancelled() or release.task.exception() is not None
                ):
                    self._schedule_control_release(
                        plugin_id, release.package_digest, release.callback
                    )

        errors: list[Exception] = []
        seen: set[str] = set()
        for generation in reversed(generations):
            if generation.record.generation_id in seen:
                continue
            seen.add(generation.record.generation_id)
            pending = generation.cleanup
            if pending is None or pending.done():
                generation.cleanup_error = None
                self._schedule_retirement(generation, reason="shutdown")
                pending = generation.cleanup
            assert pending is not None
            await asyncio.wait((pending,), timeout=self.stop_timeout_seconds)
            if not pending.done():
                errors.append(
                    TimeoutError(
                        f"plugin cleanup is still running: {generation.record.generation_id}"
                    )
                )
            elif generation.cleanup_error is not None:
                errors.append(generation.cleanup_error)
        releases = tuple(release.task for release in self._control_releases.values())
        if releases:
            finished, pending_releases = await asyncio.wait(
                releases, timeout=self.stop_timeout_seconds
            )
            for task in finished:
                if task.cancelled():
                    errors.append(RuntimeError("Session controller cleanup was cancelled"))
                elif isinstance(error := task.exception(), Exception) and error not in errors:
                    errors.append(error)
            if pending_releases:
                errors.append(TimeoutError("Session controller cleanup is still running"))
        if errors:
            raise ExceptionGroup("plugin runtime shutdown failed", errors)

    async def _transition_state_locked(
        self,
        *,
        expected: PluginStateDocument,
        candidate_state: PluginStateDocument,
        rebuild_ids: set[str] | None = None,
        remove_ids: set[str] | None = None,
        close_gate_ids: set[str] | None = None,
        graph: PluginLockGraph | None = None,
        startup: bool = False,
        disable_request: tuple[PluginRuntimeCandidate, ReleasePluginControls | None] | None = None,
        reason: str,
        on_published: Callable[[], None] | None = None,
    ) -> None:
        """Prepare a complete candidate before committing state and catalog together."""

        if self._closed:
            raise RuntimeError("plugin runtime is closed")
        self._ensure_catalog()
        publishes_state = candidate_state is not expected
        if rebuild_ids or graph is not None:
            # Check the source before running plugin code. Pure catalog edits reach the same CAS.
            candidate_state = await run_blocking(self._checked_candidate, expected, candidate_state)
        requested_rebuilds = set(rebuild_ids or ())
        requested_removals = set(remove_ids or ())
        gated_removals = set(close_gate_ids or ())
        known_ids = {
            *expected.plugins,
            *self.builtin_plugins.plugin_ids,
            *self._active,
            *(generation.candidate.plugin_id for generation in self._retired.values()),
        }
        unknown = (requested_rebuilds | requested_removals | gated_removals) - known_ids
        if unknown:
            raise KeyError(f"plugin is not available: {sorted(unknown)[0]}")
        requested_rebuilds -= requested_removals

        if graph is None and requested_rebuilds:
            graph = self._resolve_dependencies(candidate_state, roots=requested_rebuilds)
        build_ids = set(requested_rebuilds)
        if graph is not None:
            for node in graph.nodes:
                active = self._active.get(node.plugin_id)
                release_id = node.release_id
                if active is None or active.candidate.release_id != release_id:
                    build_ids.add(node.plugin_id)

        candidates: dict[str, PluginGeneration] = {}
        graph_nodes = {node.plugin_id: node for node in graph.nodes} if graph is not None else {}
        published = False
        try:
            if graph is not None:
                for node in graph.nodes:
                    if node.plugin_id not in build_ids:
                        continue
                    if startup and any(
                        dependency in build_ids and dependency not in candidates
                        for dependency in node.dependencies
                    ):
                        continue
                    try:
                        candidates[node.plugin_id] = await self._prepare_generation(
                            candidate_state, node, graph_nodes, candidates, requested_removals
                        )
                    except Exception as exc:
                        if not startup:
                            raise PluginCandidateBuildError(node.plugin_id, exc) from exc
                        await self._record_failure(
                            self._runtime_candidate(candidate_state, node.plugin_id),
                            "startup",
                            exc,
                        )

            next_generations = {
                plugin_id: generation
                for plugin_id, generation in self._active.items()
                if plugin_id not in requested_removals and plugin_id not in build_ids
            }
            next_generations.update(candidates)
            while True:
                try:
                    for plugin_id, candidate in candidates.items():
                        if candidate.record.status == "stopping" or _worker_unavailable(candidate):
                            raise PluginCandidateBuildError(
                                plugin_id,
                                PluginGenerationStartError("candidate exited before publication"),
                            )
                    catalog = self._build_catalog(
                        next_generations,
                        state=candidate_state,
                        graph=graph
                        if startup or next_generations.keys() == requested_rebuilds
                        else None,
                    )
                    break
                except (CatalogContributionError, PluginCandidateBuildError) as exc:
                    if not startup or graph is None or exc.plugin_id not in candidates:
                        raise
                    await self._record_failure(candidates[exc.plugin_id].candidate, "startup", exc)
                    rejected = {exc.plugin_id}
                    for node in graph.nodes:
                        if rejected.intersection(node.dependencies):
                            rejected.add(node.plugin_id)
                    discarded = tuple(
                        candidates.pop(key)
                        for key in reversed(tuple(candidates))
                        if key in rejected
                    )
                    for key in rejected:
                        next_generations.pop(key, None)
                    await self._discard_candidates(discarded)
            if self._closed:
                raise RuntimeError("plugin runtime closed during candidate preparation")

            async def publish() -> None:
                nonlocal published
                await asyncio.to_thread(
                    self.store.commit_candidate_state,
                    expected,
                    candidate_state if publishes_state else expected,
                )

                previous = {
                    plugin_id: generation
                    for plugin_id, generation in self._active.items()
                    if plugin_id in requested_removals or plugin_id in build_ids
                }
                owned = (*self._active.values(), *self._retired.values())
                revoke_dependent_generations(
                    owned,
                    {
                        item.record.generation_id
                        for item in owned
                        if item.record.plugin_id in gated_removals
                    },
                )
                for generation in candidates.values():
                    if generation.data_store is not None:
                        generation.data_store.activate()
                    generation.tasks.activate()
                    generation.gate.open()
                self._active = next_generations
                for plugin_id in candidates.keys() | requested_removals:
                    self._failed.pop(plugin_id, None)
                for generation in next_generations.values():
                    if _worker_unavailable(generation):
                        self._revoke_failed_worker(generation)
                self._publish_catalog(catalog)
                published = True
                if on_published is not None:
                    on_published()
                for generation in previous.values():
                    generation.retiring = True
                    self._retired[generation.record.generation_id] = generation

                if disable_request is not None:
                    target, release = disable_request
                    self._schedule_control_release(target.plugin_id, target.package_digest, release)
                    for generation in self._retired.values():
                        if (
                            generation.record.plugin_id == target.plugin_id
                            and generation.cleanup is not None
                            and generation.cleanup.done()
                        ):
                            generation.cleanup_error = None
                            self._schedule_retirement(generation, reason="disable")
                await self._finish_publication(previous, candidates, graph=graph, reason=reason)

            handover = asyncio.create_task(
                publish(),
                name="ouro-plugin-publication",
            )
            try:
                await asyncio.shield(handover)
            except asyncio.CancelledError:
                await settle_owned_tasks(handover)
                handover.result()
                raise
        except BaseException:
            if not published:
                await self._discard_candidates(tuple(reversed(tuple(candidates.values()))))
            raise

    def _checked_candidate(
        self, expected: PluginStateDocument, candidate: PluginStateDocument
    ) -> PluginStateDocument:
        current = self.store.read_state()
        if current != expected:
            raise PluginStateConflictError(
                "plugin state changed before the activation candidate could build"
            )
        if candidate is expected:
            return current
        return PluginStateDocument.model_validate(candidate.model_dump(mode="python"))

    async def _prepare_generation(
        self,
        state: PluginStateDocument,
        node: LockedPluginDependency,
        graph_nodes: dict[str, LockedPluginDependency],
        candidates: dict[str, PluginGeneration],
        removals: set[str],
    ) -> PluginGeneration:
        if self._cleanup_status(node.plugin_id) is not None:
            raise PluginGenerationStartError(f"plugin resources have not stopped: {node.plugin_id}")
        readiness = self._candidate_readiness(state, node.plugin_id)
        if readiness != "ready":
            raise PluginGenerationStartError(
                f"plugin candidate is not activation-ready: {node.plugin_id}: {readiness}"
            )
        dependencies: dict[str, PluginGeneration] = {}
        for dependency_id in node.dependencies:
            dependency_node = graph_nodes[dependency_id]
            dependency = candidates.get(dependency_id) or self._active.get(dependency_id)
            if dependency is None or dependency_id in removals:
                raise PluginDependencyError(
                    f"required plugin generation is unavailable: {dependency_id}"
                )
            expected_release_id = dependency_node.release_id
            if dependency.candidate.release_id != expected_release_id:
                raise PluginDependencyError(f"required plugin generation is stale: {dependency_id}")
            dependencies[dependency_id] = dependency
        return await self._build_generation(
            self._runtime_candidate(state, node.plugin_id),
            dependencies=dependencies,
        )

    async def _discard_candidates(self, candidates: tuple[PluginGeneration, ...]) -> None:
        cleanup = []
        for generation in candidates:
            generation.revoke(cancel=True)
            self._schedule_retirement(generation, reason="startup_failed")
            assert generation.cleanup is not None
            cleanup.append(generation.cleanup)
        if cleanup:
            await asyncio.wait(cleanup, timeout=self.stop_timeout_seconds)

    async def _finish_publication(
        self,
        previous: dict[str, PluginGeneration],
        candidates: dict[str, PluginGeneration],
        *,
        graph: PluginLockGraph | None,
        reason: str,
    ) -> None:
        if candidates:
            await self._handover_background_services(previous, candidates, graph=graph)
        retirement_order = (
            graph.shutdown_order if graph is not None else tuple(sorted(previous, reverse=True))
        )
        scheduled: set[str] = set()
        for plugin_id in retirement_order:
            generation = previous.get(plugin_id)
            if generation is None:
                continue
            scheduled.add(plugin_id)
            self._schedule_retirement(
                generation,
                reason=_retirement_reason(
                    reason,
                    replaced=plugin_id in candidates,
                    old=generation,
                    new=candidates.get(plugin_id),
                ),
            )
        for plugin_id in sorted(set(previous) - scheduled, reverse=True):
            generation = previous[plugin_id]
            self._schedule_retirement(
                generation,
                reason=_retirement_reason(
                    reason,
                    replaced=plugin_id in candidates,
                    old=generation,
                    new=candidates.get(plugin_id),
                ),
            )

    def _candidate_readiness(
        self,
        state: PluginStateDocument,
        plugin_id: str,
    ) -> PluginStatus:
        if not self._desired_enabled(state, plugin_id):
            return "disabled"
        if self.builtin_plugins.get(plugin_id) is not None:
            return "ready"
        record = state.plugins.get(plugin_id)
        if record is None:
            return "invalid"
        installed = record.selected()
        if installed is None:
            return "invalid"
        package_root = self.store.package_path(record.plugin_id, installed.package_digest)
        return plugin_install_readiness(installed, record.activation, package_root)

    def _dependency_blockers(
        self,
        state: PluginStateDocument,
        plugin_id: str,
    ) -> list[tuple[str, PluginStatus]]:
        graph = self._resolve_dependencies(state, roots={plugin_id})
        blockers: list[tuple[str, PluginStatus]] = []
        for node in graph.nodes:
            if node.plugin_id == plugin_id:
                continue
            active = self._active.get(node.plugin_id)
            if active is not None and active.record.status in {"active", "degraded"}:
                continue
            release_id = node.release_id
            if self._failed.get(node.plugin_id) == release_id:
                status: PluginStatus = "failed"
            else:
                status = self._candidate_readiness(state, node.plugin_id)
            blockers.append((node.plugin_id, status))
        return blockers

    def _resolve_dependencies(
        self,
        state: PluginStateDocument,
        *,
        roots: set[str] | None = None,
    ) -> PluginLockGraph:
        return resolve_plugin_dependencies(
            state,
            roots=roots,
            builtin_contracts=self.builtin_contracts,
        )

    def _dependency_diagnostic(
        self,
        state: PluginStateDocument,
        plugin_id: str,
    ) -> PluginDiagnostic | None:
        if not self._plugin_available(state, plugin_id) or not self._desired_enabled(
            state, plugin_id
        ):
            return None
        try:
            blockers = self._dependency_blockers(state, plugin_id)
        except PluginDependencyError as error:
            return PluginDiagnostic(
                code="plugin_dependency_resolution_failed",
                phase="dependencies",
                message=redact_text(str(error)),
                plugin_id=plugin_id,
                suggested_action="Install and select compatible plugin dependencies.",
            )
        if not blockers:
            return None
        detail = ", ".join(f"{item_id} ({status})" for item_id, status in blockers)
        return PluginDiagnostic(
            code="plugin_dependency_blocked",
            phase="dependencies",
            message=f"plugin dependencies are not active: {detail}",
            plugin_id=plugin_id,
            suggested_action="Repair or retry the blocked dependency.",
        )

    def _ensure_catalog(self) -> ExtensionCatalog:
        with self._catalog_pointer_lock:
            current = self._current_catalog
            if (
                current is not None
                and self._catalog_base is not None
                and self._catalog_base.tool_registry_revision == self.tools.revision
            ):
                return current
            catalog_base = self._capture_catalog_base()
            catalog = (
                build_extension_catalog(catalog_base, ())
                if current is None
                else current.rebase(catalog_base)
            )
            self._catalog_base = catalog_base
            self._current_catalog = catalog
            return catalog

    def _capture_catalog_base(self) -> ExtensionCatalogBase:
        return ExtensionCatalogBase.capture(
            tools=self.tools,
            observers=self.observers,
            context_providers=self.context_providers,
            system_prompt_providers=self.system_prompt_providers,
            commands=self.commands,
            compaction=self.compaction,
            continuations=self.continuations,
            prompt_policies=self.prompt_policies,
            turn_policies=self.turn_policies,
            tool_policies=self.tool_policies,
            skills=self.base_skills,
        )

    def _build_catalog(
        self,
        generations: dict[str, PluginGeneration],
        *,
        state: PluginStateDocument | None = None,
        graph: PluginLockGraph | None = None,
    ) -> ExtensionCatalog:
        self._ensure_catalog()
        assert self._catalog_base is not None
        if not generations:
            ordered_ids: tuple[str, ...] = ()
        elif graph is not None:
            ordered_ids = tuple(key for key in graph.activation_order if key in generations)
        elif state is None:
            raise ValueError("plugin state is required to order active generations")
        else:
            graph = self._resolve_dependencies(state, roots=set(generations))
            ordered_ids = graph.activation_order
            if set(ordered_ids) != set(generations):
                raise PluginDependencyError(
                    "active plugin generations do not match the resolved dependency graph"
                )
        return build_extension_catalog(
            self._catalog_base,
            tuple(generations[plugin_id] for plugin_id in ordered_ids),
            tool_groups=tuple(
                group
                for plugin_id in ordered_ids
                if (endpoint := generations[plugin_id].tool_groups) is not None
                for group in endpoint.versions
            ),
            dependencies={
                plugin_id: tuple(
                    item.plugin_id for item in generation.candidate.manifest.dependencies.plugins
                )
                for plugin_id, generation in generations.items()
            },
        )

    async def _publish_tool_group(
        self,
        endpoint: PluginToolGroups,
        group_id: str,
        version: ToolGroupVersion | None,
        expected: ToolGroupVersion | None,
    ) -> None:
        # A lifecycle mutation may be draining the calling callback. Never wait
        # for that same mutation from inside plugin code.
        if self._mutation_lock.locked():
            raise RuntimeError("tool groups cannot change during plugin lifecycle mutation")
        async with self._mutation_lock:
            endpoint.require_writable()
            active = self._active.get(endpoint.record.plugin_id)
            if active is None or active.tool_groups is not endpoint:
                raise RuntimeError("only the current generation can publish tool groups")
            if expected is not None and endpoint.get(group_id) is not expected:
                return
            groups = [
                group
                for generation in self._active.values()
                if generation.tool_groups is not None
                for group in generation.tool_groups.versions
                if not (generation.tool_groups is endpoint and group.group_id == group_id)
            ]
            if version is not None:
                groups.append(version)
            current = self._ensure_catalog()
            assert self._catalog_base is not None
            catalog = current.with_tool_groups(self._catalog_base, groups)
            with self._catalog_pointer_lock:
                self._current_catalog = catalog
                endpoint.commit(group_id, version)

    def _publish_catalog(self, catalog: ExtensionCatalog) -> None:
        with self._catalog_pointer_lock:
            self._current_catalog = catalog
        if self._task_service is not None:
            self._task_service.notify_plugin_change()

    def _schedule_retirement(
        self,
        generation: PluginGeneration,
        *,
        reason: StopReason,
    ) -> None:
        generation.retiring = True
        self._retired[generation.record.generation_id] = generation
        if generation.lease_count == 0:
            generation.retirement_ready.set()
        if generation.cleanup is not None and not generation.cleanup.done():
            return
        task = asyncio.create_task(
            self._retire_generation(generation, reason=reason),
            name=f"ouro-plugin-retire-{generation.record.generation_id}",
        )
        generation.cleanup = task
        self._retirement_tasks.add(task)
        task.add_done_callback(self._retirement_tasks.discard)

    def _worker_diagnostic(self, active: PluginGeneration, code: str, message: str) -> None:
        candidate = active.candidate
        active.diagnostics.append(
            PluginDiagnostic(
                code=code,
                phase="worker",
                severity="warning",
                message=active.redactor.redact(message),
                plugin_id=candidate.plugin_id,
                version=candidate.version,
                plugin_class=candidate.plugin_class,
                release_id=candidate.release_id,
                package_digest=candidate.package_digest,
                generation_id=active.record.generation_id,
            )
        )
        if code == "worker_exit":
            self._revoke_failed_worker(active)

    def _revoke_failed_worker(self, generation: PluginGeneration) -> None:
        generation.revoke(cancel=True)
        revoke_dependent_generations(
            (*self._active.values(), *self._retired.values()),
            {generation.record.generation_id},
        )
        if self._active.get(generation.record.plugin_id) is generation:
            self._schedule_generation_failure(generation)

    def _schedule_generation_failure(self, generation: PluginGeneration) -> None:
        if self._closed or generation.retiring:
            return
        generation.retiring = True
        task = asyncio.create_task(
            self._handle_generation_failure(generation),
            name=f"ouro-plugin-failure-{generation.record.generation_id}",
        )
        self._retirement_tasks.add(task)
        task.add_done_callback(self._retirement_tasks.discard)

    async def _handle_generation_failure(
        self,
        generation: PluginGeneration,
    ) -> None:
        async with self._mutation_lock:
            if self._closed:
                return
            current = self._active.get(generation.candidate.plugin_id)
            if current is not generation:
                return
            expected = await run_blocking(self.store.read_state)
            affected = desired_dependant_closure(
                expected,
                {generation.candidate.plugin_id},
                builtin_contracts=self.builtin_contracts,
            )
            try:
                await self._transition_state_locked(
                    expected=expected,
                    candidate_state=expected,
                    remove_ids=affected,
                    close_gate_ids=affected,
                    reason="failure",
                )
            except Exception as exc:  # noqa: BLE001 - gate is already fail-closed.
                generation.record.status = "failed"
                self._diagnostics.append(
                    PluginDiagnostic(
                        code="plugin_failure_reconciliation_failed",
                        phase="reconcile",
                        message=f"{type(exc).__name__}: {redact_text(str(exc))}",
                        plugin_id=generation.candidate.plugin_id,
                        version=generation.candidate.version,
                        plugin_class=generation.candidate.plugin_class,
                        release_id=generation.candidate.release_id,
                        package_digest=generation.candidate.package_digest,
                        generation_id=generation.record.generation_id,
                        suggested_action="Retry plugin restart or restart OURO.",
                    )
                )
                return
            self._failed[generation.candidate.plugin_id] = generation.candidate.release_id
            await run_blocking(
                self.store.append_audit,
                PluginAuditEvent(
                    action="failure",
                    plugin_id=generation.candidate.plugin_id,
                    package_digest=generation.candidate.package_digest,
                    metadata={
                        "plugin_class": generation.candidate.plugin_class,
                        "release_id": generation.candidate.release_id,
                    },
                    result="failed",
                    detail="worker generation exited unexpectedly",
                ),
            )

    async def _retire_generation(
        self,
        generation: PluginGeneration,
        *,
        reason: StopReason,
    ) -> None:
        await generation.retirement_ready.wait()
        try:
            if generation.cleanup_error is not None:
                raise generation.cleanup_error
            await self._stop_generation(generation, reason=reason)
        except Exception as exc:  # noqa: BLE001 - retirement cannot corrupt current catalog.
            generation.cleanup_error = exc
            generation.record.status = "failed"
            self._diagnostics.append(
                PluginDiagnostic(
                    code="plugin_retirement_failed",
                    phase="retire",
                    message=generation.describe_error(exc),
                    plugin_id=generation.candidate.plugin_id,
                    version=generation.candidate.version,
                    plugin_class=generation.candidate.plugin_class,
                    release_id=generation.candidate.release_id,
                    package_digest=generation.candidate.package_digest,
                    generation_id=generation.record.generation_id,
                    suggested_action="Resolve the cleanup failure, then disable the plugin again.",
                )
            )

    async def _handover_background_services(
        self,
        previous: dict[str, PluginGeneration],
        candidates: dict[str, PluginGeneration],
        *,
        graph: PluginLockGraph | None,
    ) -> None:
        shutdown_order = (
            graph.shutdown_order if graph is not None else tuple(sorted(previous, reverse=True))
        )
        for plugin_id in shutdown_order:
            generation = previous.get(plugin_id)
            if generation is not None:
                try:
                    with self._admit_lifecycle_callbacks():
                        await generation.stop_services()
                except Exception as exc:  # noqa: BLE001 - catalog publication is authoritative.
                    generation.diagnostics.append(
                        PluginDiagnostic(
                            code="plugin_background_service_stop_failed",
                            phase="background",
                            message=generation.describe_error(exc),
                            plugin_id=generation.candidate.plugin_id,
                            version=generation.candidate.version,
                            plugin_class=generation.candidate.plugin_class,
                            release_id=generation.candidate.release_id,
                            package_digest=generation.candidate.package_digest,
                            generation_id=generation.record.generation_id,
                            suggested_action="Inspect the service and restart OURO if needed.",
                        )
                    )
        activation_order = (
            graph.activation_order if graph is not None else tuple(sorted(candidates))
        )
        for plugin_id in activation_order:
            generation = candidates.get(plugin_id)
            if generation is not None and generation.gate.is_open:
                await self._start_generation_services(generation)

    async def _start_generation_services(
        self,
        generation: PluginGeneration,
        *,
        scopes: frozenset[BackgroundServiceScope] | None = None,
    ) -> None:
        if scopes is None:
            scopes = frozenset({"host", "home"} if self._home_services_owner else {"host"})
        if any(
            old.candidate.plugin_id == generation.candidate.plugin_id
            and any(service.scope in scopes for service in old.started_services)
            for old in self._retired.values()
            if old is not generation
        ):
            generation.record.status = "degraded"
            generation.diagnostics.append(
                PluginDiagnostic(
                    code="plugin_background_service_handover_blocked",
                    phase="background",
                    message="Previous generation has not released its background services",
                    plugin_id=generation.candidate.plugin_id,
                    generation_id=generation.record.generation_id,
                    suggested_action="Resolve plugin cleanup before enabling it.",
                )
            )
            return
        try:
            with self._admit_lifecycle_callbacks():
                await generation.start_services(scopes=scopes)
        except Exception as exc:
            generation.record.status = "degraded"
            generation.diagnostics.append(
                PluginDiagnostic(
                    code="plugin_background_service_start_failed",
                    phase="background",
                    message=generation.describe_error(exc),
                    plugin_id=generation.candidate.plugin_id,
                    generation_id=generation.record.generation_id,
                    suggested_action="Fix the background service and restart the plugin.",
                )
            )
            try:
                with self._admit_lifecycle_callbacks():
                    await generation.stop_services(scopes=scopes)
            except Exception:
                generation.record.status = "failed"

    async def _build_generation(
        self,
        candidate: PluginRuntimeCandidate,
        *,
        dependencies: dict[str, PluginGeneration],
    ) -> PluginGeneration:
        validate_manifest_compatibility(candidate.manifest)
        configuration = candidate.configuration
        generation = PluginGenerationRecord(
            generation_id=new_id("plg"),
            plugin_id=candidate.plugin_id,
            version=candidate.version,
            plugin_class=candidate.plugin_class,
            release_id=candidate.release_id,
            runtime_kind=candidate.manifest.runtime.kind,
            configuration_revision_id=configuration.revision_id,
            plugin_api_version=PLUGIN_API_VERSION,
            worker_protocol_version=(
                candidate.manifest.runtime.protocol
                if candidate.manifest.runtime.kind == "worker"
                else None
            ),
            status="starting",
        )
        generation_gate = GenerationGate(generation.generation_id, initially_open=False)
        diagnostics: list[PluginDiagnostic] = []
        redactor = SensitiveValueRedactor()

        def task_failure(exc: Exception) -> None:
            if generation.status == "active":
                generation.status = "degraded"
            diagnostics.append(
                PluginDiagnostic(
                    code="plugin_background_task_failed",
                    phase="background",
                    message=f"{type(exc).__name__}: {redactor.redact(str(exc))}",
                    plugin_id=candidate.plugin_id,
                    version=candidate.version,
                    plugin_class=candidate.plugin_class,
                    release_id=candidate.release_id,
                    package_digest=candidate.package_digest,
                    generation_id=generation.generation_id,
                )
            )

        tasks = OwnedTaskGroup(task_failure, active=False)
        resources: list[Any] = []
        package_root = (
            await run_blocking(
                self.store.verify_package, candidate.plugin_id, candidate.package_digest
            )
            if candidate.package_digest is not None
            else candidate.root
        )
        active = PluginGeneration(
            record=generation,
            candidate=candidate,
            instance=_DeclarativePluginInstance(),
            contributions=PreparedContributionSet(
                owner=ContributionOwner(
                    plugin_id=candidate.plugin_id,
                    plugin_class=candidate.plugin_class,
                    release_id=candidate.release_id,
                    generation_id=generation.generation_id,
                    package_digest=candidate.package_digest,
                )
            ),
            gate=generation_gate,
            tasks=tasks,
            redactor=redactor,
            dependencies=tuple(dependencies.values()),
            resources=resources,
            diagnostics=diagnostics,
        )
        active.services = ServiceEndpoint(
            candidate.plugin_id,
            gate=generation_gate,
            bind=active.bind,
            dependencies={
                key: dependency.services
                for key, dependency in dependencies.items()
                if dependency.services is not None
            },
        )
        if candidate.manifest.tool_groups:
            active.tool_groups = PluginToolGroups(
                candidate.manifest,
                generation,
                active.contributions.owner,
                generation_gate,
                self._publish_tool_group,
            )
        permissions = frozenset(request.id for request in candidate.manifest.permissions)
        processes = PluginProcessService(
            generation_gate,
            permissions,
        )
        environment = PluginEnvironmentService(self._instruction_loader, generation_gate)
        native_run_ports = PluginNativePorts(
            generation_gate,
            permissions,
            plugin_id=candidate.plugin_id,
            generation_service=self._model_generation,
        )
        scheduler = (
            NativePluginScheduler(
                self._task_service,
                candidate.plugin_id,
                generation_gate,
                permissions,
            )
            if self._task_service is not None
            else None
        )
        try:
            active.data_lock = self.store.data_lock(candidate.plugin_id)
            if not active.data_lock.acquire():
                raise RuntimeError(f"plugin data is in use for maintenance: {candidate.plugin_id}")
            credential_slots = BoundCredentialResolver(
                dict(configuration.credential_refs), self.credential_resolver, redactor
            )
            resolved_credentials: dict[str, str] = {}
            specification = candidate.manifest.configuration
            if specification is not None:
                for slot, declaration in specification.credentials.items():
                    if declaration.required:
                        resolved_credentials[slot] = credential_slots.resolve(slot)
            if candidate.manifest.runtime.kind == "python-inprocess":
                contributions = await prepare_inprocess_instance(
                    active,
                    package_root,
                    data_root=self.store.data_root,
                    artifact_root=self.store.home / "artifacts",
                    credentials=credential_slots,
                    permissions=permissions,
                    environment=environment,
                    processes=processes,
                    native=native_run_ports,
                    scheduler=scheduler,
                )
            elif candidate.manifest.runtime.kind == "worker":
                for slot in configuration.credential_refs:
                    if slot not in resolved_credentials:
                        resolved_credentials[slot] = credential_slots.resolve(slot)
                active.instance = WorkerPluginInstance(
                    candidate.manifest,
                    package_root=package_root,
                    package_digest=candidate.package_digest,
                    permissions=permissions,
                    configuration=configuration.values_dict(),
                    data_directory=self.store.data_root / candidate.plugin_id,
                    credentials=resolved_credentials,
                    diagnostic=partial(self._worker_diagnostic, active),
                    environment=environment,
                    services=active.services,
                    processes=processes,
                    models=native_run_ports,
                    tools=native_run_ports,
                    tool_groups=active.tool_groups,
                    scheduler=scheduler,
                )
                contributions = await active.instance.prepare()
            else:
                contributions = PluginContributions()
            active.services.prepare(candidate.manifest.exports, contributions.services)
            contributions.providers = [
                replace(item, redactor=redactor) for item in contributions.providers
            ]
            prepared_resources = await prepare_generation_resources(
                GenerationResourceRequest(
                    candidate=candidate,
                    generation=generation,
                    package_root=package_root,
                    configuration=configuration,
                    credential_resolver=self.credential_resolver,
                    own_resource=resources.append,
                )
            )
            prepared = prepare_contributions(
                candidate,
                generation,
                contributions,
                resource_skills=prepared_resources.skills,
                discovered_tools=prepared_resources.discovered_tools,
                mcp_server_ids=prepared_resources.mcp_server_ids,
            )
            if prepared_resources.degraded_reasons:
                prepared = replace(
                    prepared,
                    degraded_reasons=(
                        *prepared.degraded_reasons,
                        *prepared_resources.degraded_reasons,
                    ),
                )
            generation.execution_contract_hash = build_execution_contract_hash(
                plugin_id=generation.plugin_id,
                release_id=candidate.release_id,
                runtime_kind=generation.runtime_kind,
                configuration_revision_id=generation.configuration_revision_id,
                dependencies=(plugin_implementation(item.record) for item in dependencies.values()),
                plugin_api_version=candidate.execution_api_version,
                worker_protocol_version=generation.worker_protocol_version,
            )
            prepared = bind_execution_contract(
                prepared,
                generation.execution_contract_hash,
            )
            active.contributions = prepared
            if active.tool_groups is not None:
                active.tool_groups.prepare(contributions.tool_groups)
            elif contributions.tool_groups:
                raise ValueError("plugin returned undeclared tool groups")
            await active.instance.start()
            if _worker_unavailable(active):
                raise RuntimeError("plugin worker exited during candidate activation")
            if generation.status in {"stopping", "failed"}:
                raise RuntimeError("plugin generation failed during candidate activation")
            generation.status = "degraded" if prepared.degraded_reasons else "active"
            for reason in prepared.degraded_reasons:
                diagnostics.append(
                    PluginDiagnostic(
                        code="plugin_optional_contribution_unavailable",
                        phase="prepare",
                        severity="warning",
                        message=f"optional contribution is unavailable: {redact_text(reason)}",
                        plugin_id=candidate.plugin_id,
                        version=candidate.version,
                        plugin_class=candidate.plugin_class,
                        release_id=candidate.release_id,
                        package_digest=candidate.package_digest,
                        generation_id=generation.generation_id,
                    )
                )
            return active
        except BaseException as exc:
            await self._discard_candidates((active,))
            if isinstance(exc, Exception):
                raise PluginGenerationStartError(
                    f"{type(exc).__name__}: {redactor.redact(str(exc))}"
                ) from None
            raise

    def _schedule_control_release(
        self, plugin_id: str, package_digest: str | None, release: ReleasePluginControls | None
    ) -> None:
        previous = self._control_releases.get(plugin_id)
        if previous is not None:
            if not previous.task.done():
                return
            release = previous.callback
            package_digest = previous.package_digest
        if release is None:
            return
        owners = tuple(
            generation
            for generation in self._retired.values()
            if generation.record.plugin_id == plugin_id and generation.can_release_controls
        )
        task = asyncio.create_task(
            self._release_retiring_controls(plugin_id, owners, release),
            name=f"ouro-plugin-controls-{plugin_id}",
        )
        self._control_releases[plugin_id] = _ControlRelease(package_digest, release, task)
        task.add_done_callback(partial(self._control_release_finished, plugin_id, bool(owners)))

    async def _release_retiring_controls(
        self, plugin_id: str, owners: tuple[PluginGeneration, ...], release: ReleasePluginControls
    ) -> None:
        for owner in owners:
            await owner.gate.wait_drained()
        controllers = tuple(
            controller
            for owner in owners
            if not _worker_unavailable(owner)
            for controller in owner.contributions.session_controllers
        )
        if forced := await release(plugin_id, controllers):
            self._diagnostics.append(
                PluginDiagnostic(
                    code="plugin_controls_force_released",
                    phase="retire",
                    severity="warning",
                    plugin_id=plugin_id,
                    message=f"Host released {forced} activations. Private cleanup is unconfirmed.",
                )
            )

    def _control_release_finished(
        self, plugin_id: str, has_retiring_owner: bool, task: asyncio.Task[None]
    ) -> None:
        if task.cancelled():
            return
        if (error := task.exception()) is not None:
            if has_retiring_owner:
                return
            self._diagnostics.append(
                PluginDiagnostic(
                    code="plugin_control_release_failed",
                    phase="retire",
                    plugin_id=plugin_id,
                    message=redact_text(str(error)),
                    retryable=True,
                    suggested_action="Resolve the Session error and disable the plugin again.",
                )
            )
        elif self._control_releases[plugin_id].task is task:
            del self._control_releases[plugin_id]

    async def _stop_generation(
        self,
        generation: PluginGeneration,
        *,
        reason: StopReason,
    ) -> None:
        if release := self._control_releases.get(generation.candidate.plugin_id):
            await release.task
        await generation.stop(reason=reason, timeout=self.stop_timeout_seconds)
        self._diagnostics.extend(generation.diagnostics)
        generation.diagnostics.clear()
        self._retired.pop(generation.record.generation_id, None)

    def _plugin_available(self, state: PluginStateDocument, plugin_id: str) -> bool:
        return plugin_id in state.plugins or self.builtin_plugins.get(plugin_id) is not None

    def _desired_enabled(self, state: PluginStateDocument, plugin_id: str) -> bool:
        definition = self.builtin_plugins.get(plugin_id)
        if definition is not None:
            return builtin_desired_enabled(state, definition.dependency_contract())
        return state.require_plugin(plugin_id).activation.desired_enabled

    def _with_desired_enabled(
        self, state: PluginStateDocument, plugin_ids: tuple[str, ...], desired_enabled: bool
    ) -> PluginStateDocument:
        records = state.plugins.copy()
        overrides = state.builtin_activation_overrides.copy()
        for plugin_id in plugin_ids:
            if self.builtin_plugins.get(plugin_id) is not None:
                overrides[plugin_id] = BuiltinPluginActivationOverride(
                    desired_enabled=desired_enabled
                )
            else:
                record = state.require_plugin(plugin_id)
                activation = record.activation.model_copy(
                    update={"desired_enabled": desired_enabled}
                )
                records[plugin_id] = record.model_copy(update={"activation": activation})
        return state.model_copy(
            update={"plugins": records, "builtin_activation_overrides": overrides}
        )

    def _runtime_candidate(
        self,
        state: PluginStateDocument,
        plugin_id: str,
    ) -> PluginRuntimeCandidate:
        definition = self.builtin_plugins.get(plugin_id)
        if definition is not None:
            if plugin_id in state.plugins:
                raise PluginDependencyError(
                    f"builtin plugin identity is also installed as a user plugin: {plugin_id}"
                )
            return PluginRuntimeCandidate(
                plugin_class="builtin",
                manifest=definition.manifest,
                release_id=definition.release_id,
                root=definition.root,
                configuration=definition.configuration,
                source_kind="builtin",
                public_source="bundled with OURO",
                factory=definition.factory,
                execution_api_version=definition.execution_api_version,
            )
        record = state.require_plugin(plugin_id)
        installed = record.require_install()
        configuration = record.activation.configuration_for(installed.package_digest)
        if configuration is None:
            raise RuntimeError("plugin configuration revision is unavailable")
        return PluginRuntimeCandidate(
            plugin_class="user",
            manifest=installed.manifest,
            release_id=installed.package_digest,
            root=self.store.package_path(plugin_id, installed.package_digest),
            configuration=configuration,
            source_kind=installed.provenance.source_kind,
            public_source=installed.provenance.public_source,
            package_digest=installed.package_digest,
        )

    async def _record_failure(
        self,
        candidate: PluginRuntimeCandidate,
        phase: str,
        exc: Exception,
    ) -> None:
        diagnostic = PluginDiagnostic(
            code="plugin_activation_failed",
            phase=phase,
            message=f"{type(exc).__name__}: {redact_text(str(exc))}",
            plugin_id=candidate.plugin_id,
            version=candidate.version,
            plugin_class=candidate.plugin_class,
            release_id=candidate.release_id,
            package_digest=candidate.package_digest,
            retryable=True,
            suggested_action="Review plugin diagnostics and retry activation.",
        )
        self._diagnostics.append(diagnostic)
        self._failed[candidate.plugin_id] = candidate.release_id
        await run_blocking(
            self.store.append_audit,
            PluginAuditEvent(
                action="activation",
                plugin_id=candidate.plugin_id,
                package_digest=candidate.package_digest,
                result="failed",
                detail=diagnostic.message,
                metadata={
                    "plugin_class": candidate.plugin_class,
                    "release_id": candidate.release_id,
                },
            ),
        )


class _DeclarativePluginInstance:
    async def start(self) -> None:
        return None

    async def stop(self, reason: StopReason, deadline: float) -> None:
        del reason, deadline


def _worker_unavailable(generation: PluginGeneration) -> bool:
    instance = generation.instance
    return isinstance(instance, WorkerPluginInstance) and not instance.is_healthy


def _retirement_reason(
    reason: str,
    *,
    replaced: bool,
    old: PluginGeneration,
    new: PluginGeneration | None,
) -> StopReason:
    if not replaced:
        return "disable" if reason == "disable" else "restart"
    if new is not None and new.candidate.release_id != old.candidate.release_id:
        return "upgrade"
    return "restart"
