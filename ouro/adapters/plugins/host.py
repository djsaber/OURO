import asyncio
from collections.abc import Mapping
from contextlib import AsyncExitStack
from copy import deepcopy
from dataclasses import asdict, replace
from functools import partial
from pathlib import Path
from types import MappingProxyType

from ouro.kernel.driver import RunDriver
from ouro.kernel.host_tools import require_unreserved_tool_name
from ouro.kernel.ports.extensions import (
    ApprovalReviewer,
    CommandSpec,
    CompactionStrategy,
    HookPoint,
    HookRegistration,
    SessionModeSpec,
    SkillPackage,
    StandaloneCommandSpec,
)
from ouro.kernel.ports.provider import ModelProviderFactory
from ouro.kernel.ports.tools import ResolvedToolCall, ToolRuntimePort, ToolWait
from ouro.kernel.session import SessionSnapshot
from ouro.kernel.tool import (
    FileScope,
    ToolCallRecord,
    ToolDefinition,
    ToolOutcomeRecord,
    valid_file_scope,
)
from ouro.kernel.values import JsonObject
from ouro.sdk import plugins as sdk

from .bridge import (
    DriverAPI,
    MCPConnection,
    MCPTools,
    NativeCatalog,
    NativeModels,
    NativeTools,
    PluginApprovalReviewer,
    Provider,
    compact,
    drive,
    request_view,
)
from .loader import InProcessPythonLoader
from .sources import PluginSourceMaterializer, source_provider
from .store import Package, PluginStore, check_package

__all__ = [
    "DriverAPI",
    "ExtensionHost",
    "MCPConnection",
    "MCPTools",
    "NativeCatalog",
    "NativeModels",
    "NativeTools",
    "Provider",
    "compact",
    "drive",
    "request_view",
]


class LoadedPackage:
    def __init__(
        self,
        module: str,
        registration: sdk.PluginRegistration,
        stack: AsyncExitStack,
        path: Path,
        display_name: str,
    ) -> None:
        self.path = path
        self.display_name = display_name
        self.module = module
        self.registration = registration
        self.stack = stack
        self.readers = 0
        self.drained = asyncio.Event()
        self.drained.set()
        self.remote: MCPTools | None = None


class RemoteTool:
    def __init__(
        self, host: ExtensionHost, owner: str, package: LoadedPackage, runtime: ToolRuntimePort
    ) -> None:
        self.host = host
        self.owner = owner
        self.package = package
        self.runtime = runtime

    def authorize(
        self, session: SessionSnapshot, call: ToolCallRecord, definition: ToolDefinition
    ) -> ResolvedToolCall | None:
        if self.host.packages.get(self.owner) is not self.package:
            return None
        return self.runtime.authorize(session, call, definition)


class PluginTool:
    def __init__(
        self, host: ExtensionHost, owner: str, tool: sdk.Tool, package: LoadedPackage
    ) -> None:
        self.package = package
        self.host = host
        self.owner = owner
        self.tool = tool
        if tool.exclusive and tool.parallel:
            raise ValueError("exclusive and parallel declarations conflict")
        self.definition = ToolDefinition(
            tool.name,
            tool.description,
            deepcopy(tool.parameters),
            result_schema=deepcopy(tool.result_schema),
            effect=tool.effect,
            batch_behavior="exclusive"
            if tool.exclusive
            else "parallel"
            if tool.parallel
            else "serial",
            resumable=tool.resumable,
            ptc_by_default=tool.ptc_by_default,
            identity=f"{owner}:{tool.name}",
            supports_unattended=tool.supports_unattended,
            source="builtin_plugin" if owner in host.store.builtins else "user_plugin",
            owner_id=owner,
        )

    def _describe_file_scope(self, arguments: JsonObject) -> FileScope | None:
        if self.tool.describe_file_scope is None:
            return None
        try:
            scope = self.tool.describe_file_scope(deepcopy(arguments))
        except Exception:
            return None
        if not isinstance(scope, sdk.FileScope):
            return None
        return valid_file_scope(scope.additive, scope.paths)

    def authorize(
        self, session: SessionSnapshot, call: ToolCallRecord, definition: ToolDefinition
    ) -> ResolvedToolCall | None:
        live = self.host.catalog.tools.get(call.tool_name)
        if (
            self.host.packages.get(self.owner) is not self.package
            or live is None
            or live.binding != definition.binding
        ):
            return None
        requirement = self.host.native.requirement(session, live)
        file_scope = self._describe_file_scope(call.arguments)
        return ResolvedToolCall(
            requirement=requirement,
            file_scope=file_scope,
            invoke=partial(self._invoke, session),
        )

    async def _invoke(
        self, session: SessionSnapshot, call: ToolCallRecord, answer: JsonObject | None
    ) -> ToolOutcomeRecord | ToolWait:
        pending = (call.interaction or {}).get("request")
        activations = (call.interaction or {}).get("mode_activations")
        result = await self.tool.invoke(
            sdk.ToolCall(
                self.host.view(session),
                deepcopy(call.arguments),
                deepcopy(answer),
                deepcopy(pending) if isinstance(pending, dict) else None,
                tuple(a for a in activations if isinstance(a, str))
                if isinstance(activations, list)
                else (),
            )
        )
        if isinstance(result, sdk.Question):
            if not isinstance(result.data, dict):
                raise ValueError("invalid plugin question")
            activation = next(
                (
                    m.activation_id
                    for m in session.modes.modes
                    if m.owner_id == self.owner and m.mode_id == result.mode_id
                ),
                None,
            )
            if result.mode_id and not activation:
                raise ValueError("question requires an active owned mode")
            return ToolWait(
                "waiting_user", {"request": result.data, "owner_activation_id": activation}
            )
        if (
            not isinstance(result, sdk.Result)
            or not isinstance(result.content, (str, list))
            or not isinstance(result.data, dict)
        ):
            raise ValueError("invalid plugin tool result")
        control: JsonObject | None = (
            {"owner_id": self.owner, "edits": [asdict(m) for m in result.edits]}
            if result.edits and not result.is_error
            else None
        )
        payload: JsonObject = {"content": result.content, "structured": result.data}
        if self.tool.exclusive and result.decision_summary:
            payload["decision_summary"] = result.decision_summary
        return ToolOutcomeRecord(
            call.batch_id,
            call.tool_call_id,
            call.attempt,
            payload,
            result.is_error,
            control,
        )


class Catalog:
    @staticmethod
    async def standalone(
        command: sdk.StandaloneCommand,
        generate: sdk.GenerateText,
        workspace: str | None,
        argument: str,
    ) -> JsonObject:
        result = await command.invoke(sdk.CommandContext(workspace, generate), argument)
        if isinstance(result, str):
            return {"content": result}
        return {"content": result.content, "data": result.data, "is_error": result.is_error}

    def __init__(self, host: ExtensionHost, packages: Mapping[str, LoadedPackage]) -> None:
        self.packages = tuple(packages.values())
        self._tool_revisions: list[tuple[NativeTools | MCPTools, object]] = []
        tools = dict(self._read_tools(host.native.tools))
        self.runtimes: dict[str, ToolRuntimePort] = {}
        commands: dict[str, CommandSpec | StandaloneCommandSpec] = {}
        modes: dict[str, SessionModeSpec] = {}
        hooks: list[HookRegistration] = []
        skills = list(host.native.skills)
        self.resolve_model = host.native.providers.resolve
        providers = dict(host.native.providers.routes)
        drivers: dict[str, RunDriver] = {}
        compactions = dict(host.native.compactions)
        approval_reviewers: dict[str, ApprovalReviewer] = dict(host.native.tools.approval_reviewers)
        for owner, loaded in packages.items():
            reg = loaded.registration
            capabilities = reg.capabilities
            for t in (
                *capabilities.tools,
                *(capabilities.dynamic_tools() if capabilities.dynamic_tools else ()),
            ):
                require_unreserved_tool_name(t.name)
                bound = PluginTool(host, owner, t, loaded)
                self.add(tools, t.name, bound.definition)
                self.runtimes[t.name] = bound
            if loaded.remote is not None:
                runtime = RemoteTool(host, owner, loaded, loaded.remote)
                for name, definition in self._read_tools(loaded.remote).items():
                    self.add(
                        tools,
                        name,
                        replace(definition, owner_id=owner, identity=f"{owner}:{name}"),
                    )
                    self.runtimes[name] = runtime
            for command in capabilities.commands:
                if isinstance(command, sdk.StandaloneCommand):
                    entry: StandaloneCommandSpec | CommandSpec = StandaloneCommandSpec(
                        command.name,
                        command.description,
                        partial(self.standalone, command),
                        owner,
                        command.usage,
                        command.options,
                    )
                else:
                    entry = CommandSpec(
                        command.name,
                        command.description,
                        partial(host.command, command),
                        owner,
                        command.usage,
                        command.options,
                    )
                self.add(commands, command.name, entry)
            for mode in reg.modes:
                self.add(
                    modes,
                    mode.name,
                    SessionModeSpec(
                        mode.name,
                        owner,
                        mode.exclusive_domain,
                        mode.branch_policy,
                        mode.projection_tags,
                    ),
                )
            hooks.extend(
                HookRegistration(
                    h.point,
                    owner,
                    partial(host.hook, h),
                    h.priority,
                    h.when_mode,
                    h.timeout_seconds,
                    phase=h.phase,
                )
                for h in reg.hooks
            )
            skills.extend(
                SkillPackage(s.name, s.description, s.location, owner, loaded.display_name)
                for s in capabilities.skills
            )
            for name, provider in reg.extensions.providers.items():
                factory: ModelProviderFactory = partial(provider_factory, provider)
                self.add(providers, name, factory)
                providers[f"{owner}/providers/{name}"] = factory
            for name, driver in reg.extensions.drivers.items():
                bound_driver: RunDriver = partial(drive, driver)
                self.add(drivers, name, bound_driver)
            for name, strategy in reg.extensions.compactions.items():
                bound_strategy: CompactionStrategy = partial(compact, strategy)
                self.add(compactions, name, bound_strategy)
            for name, reviewer in reg.extensions.approval_reviewers.items():
                self.add(approval_reviewers, name, PluginApprovalReviewer(reviewer))
        self.runtimes.update(host.native.tools.runtimes(tools))
        self.tools = MappingProxyType(tools)
        self.commands = MappingProxyType(commands)
        self.skills = tuple(skills)
        self.modes = MappingProxyType(modes)
        self.hooks = tuple(sorted(hooks, key=lambda h: h.priority))
        self.providers = MappingProxyType(providers)
        self.drivers = MappingProxyType(drivers)
        self.compactions = MappingProxyType(compactions)
        self.approval_reviewers = MappingProxyType(approval_reviewers)

    def _read_tools(self, source: NativeTools | MCPTools) -> Mapping[str, ToolDefinition]:
        # An empty server can publish tools later, including after a reconnect.
        self._tool_revisions.append((source, source.revision()))
        return source.definitions()

    def tools_changed(self) -> bool:
        return any(source.revision() != revision for source, revision in self._tool_revisions)

    @staticmethod
    def add[T](mapping: dict[str, T], name: str, value: T) -> None:
        if name in mapping:
            raise ValueError(f"duplicate contribution: {name}")
        mapping[name] = value


def provider_factory(handler: sdk.Provider, options: JsonObject) -> Provider:
    return Provider(handler, options)


class Snapshot:
    def __init__(self, catalog: Catalog) -> None:
        self.catalog = catalog
        self.tools = catalog.tools
        self.skills = catalog.skills
        self.compaction_strategies = tuple(catalog.compactions)
        self.approval_reviewers = tuple(catalog.approval_reviewers)
        self.commands = catalog.commands
        self.closed = False
        for package in catalog.packages:
            package.readers += 1
            package.drained.clear()

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            for package in self.catalog.packages:
                package.readers -= 1
                if not package.readers:
                    package.drained.set()

    def hooks_for(
        self, point: HookPoint, *, active_modes: frozenset[str] | None
    ) -> tuple[HookRegistration, ...]:
        return tuple(
            h
            for h in self.catalog.hooks
            if h.point == point
            and (active_modes is None or not h.when_mode or h.when_mode in active_modes)
        )

    def get_mode(self, mode_id: str) -> SessionModeSpec | None:
        return self.catalog.modes.get(mode_id)

    def tool_runtime(self, name: str) -> ToolRuntimePort | None:
        return self.catalog.runtimes.get(name)

    def get_provider(self, protocol: str) -> ModelProviderFactory:
        if protocol in self.catalog.providers:
            return self.catalog.providers[protocol]
        return self.catalog.resolve_model(protocol, self.catalog.providers)

    def get_driver(self, driver_id: str) -> RunDriver:
        return self.catalog.drivers[driver_id]

    def get_compaction(self, strategy_id: str) -> CompactionStrategy:
        return self.catalog.compactions[strategy_id]

    def get_approval_reviewer(self, reviewer_id: str) -> ApprovalReviewer | None:
        return self.catalog.approval_reviewers.get(reviewer_id)


class ExtensionHost:
    def __init__(self, store: PluginStore, native: NativeCatalog) -> None:
        self.store = store
        self.native = native
        self.loader = InProcessPythonLoader()
        self.packages: dict[str, LoadedPackage] = {}
        self.catalog = Catalog(self, {})
        self.lock = asyncio.Lock()
        self.started = False
        self.startup_diagnostics: tuple[JsonObject, ...] = ()
        self.retiring: dict[asyncio.Task[None], Path] = {}

    def _current_catalog(self) -> Catalog:
        if self.catalog.tools_changed():
            self.invalidate_tools()
        return self.catalog

    def snapshot(self) -> Snapshot:
        return Snapshot(self._current_catalog())

    def view(self, session: SessionSnapshot) -> sdk.Session:
        meta = session.meta
        return sdk.Session(
            meta.session_id,
            meta.kind,
            meta.workspace,
            {m.mode_id: deepcopy(m.state) for m in session.modes.modes},
            meta.approval_mode,
            meta.unattended,
            session.state.active_run_id,
            partial(self.native.tokens, meta.session_id),
            {m.mode_id: m.activation_id for m in session.modes.modes},
        )

    async def hook(
        self, hook: sdk.Hook, session: SessionSnapshot, payload: JsonObject
    ) -> JsonObject | None:
        return await hook.invoke(self.view(session), payload)

    async def command(
        self, command: sdk.Command, session: SessionSnapshot, argument: str
    ) -> JsonObject:
        result = await command.invoke(self.view(session), argument)
        return {
            "content": result.content,
            "data": result.data,
            "is_error": result.is_error,
            "run_action": result.run_action,
            "command_notice": result.command_notice,
            "edits": [asdict(edit) for edit in result.edits],
            "inputs": [asdict(item) for item in result.inputs],
        }

    def invalidate_tools(self) -> None:
        if self.started:
            self.catalog = Catalog(self, self.packages)

    async def _load(self, package: Package) -> LoadedPackage:
        stack = AsyncExitStack()
        try:
            stack.enter_context(self.store.data_lock(self.store.root / "locks" / package.owner_id))
            module, reg = self.loader.load(
                package,
                self.store.private_directory(package.owner_id),
                self.invalidate_tools,
                self.native.instructions,
                tuple(
                    slot
                    for slot, spec in self.store.credential_slots(
                        self.store.schema(package)
                    ).items()
                    if spec.get("required")
                ),
            )
            stack.callback(self.loader.unload, module)
            loaded = LoadedPackage(
                module,
                reg,
                stack,
                package.path,
                self.store.metadata(package.path).get("display_name") or package.owner_id,
            )
            if reg.capabilities.mcp:
                loaded.remote = await self.native.mcp(package.owner_id, reg.capabilities.mcp, stack)
            for service in reg.extensions.services:
                stack.push_async_callback(service.close)
                await service.start()
            return loaded
        except BaseException:
            await stack.aclose()
            raise

    async def start(self) -> set[str]:
        async with self.lock:
            if self.started:
                return set()
            loaded = {}
            disabled = set()
            self.startup_diagnostics = self.store.recover_settings()
            try:
                for package in self.store.list():
                    if package.enabled:
                        loaded[package.owner_id] = await self._load(package)
                    else:
                        disabled.add(package.owner_id)
                catalog = Catalog(self, loaded)
            except BaseException:
                for instance in reversed(loaded.values()):
                    await instance.stack.aclose()
                raise
            self.packages, self.catalog = loaded, catalog
            self.started = True
            return disabled

    async def _retire(self, package: LoadedPackage) -> None:
        await package.drained.wait()
        await package.stack.aclose()

    async def close(self) -> None:
        async with self.lock:
            self.started = False
            packages, self.packages = self.packages, {}
            self.catalog = Catalog(self, {})
            await asyncio.gather(*(self._retire(p) for p in packages.values()), *self.retiring)
            self.retiring.clear()

    def _retired(self, task: asyncio.Task[None]) -> None:
        self.retiring.pop(task, None)
        if not task.cancelled() and (error := task.exception()):
            task.get_loop().call_exception_handler(
                {"message": "Plugin shutdown failed", "exception": error}
            )

    def installed(self) -> list[JsonObject]:
        return [self.describe(p) for p in self.store.list()]

    def describe_owner(self, owner: str) -> JsonObject:
        return self.describe(self.store.get(owner))

    def describe(self, package: Package) -> JsonObject:
        owner = package.owner_id
        active = self.packages.get(owner)
        contributions: JsonObject = {}
        if active:
            capabilities = active.registration.capabilities
            catalog = self._current_catalog()
            contributions = {
                "tools": [n for n, t in catalog.tools.items() if t.owner_id == owner],
                "commands": [c.name for c in capabilities.commands],
                "skills": [s.name for s in capabilities.skills],
                "modes": [m.name for m in active.registration.modes],
                "hooks": list(dict.fromkeys(h.point for h in active.registration.hooks)),
                "mcp": [m.name for m in capabilities.mcp],
                "providers": list(active.registration.extensions.providers),
                "drivers": list(active.registration.extensions.drivers),
                "compactions": list(active.registration.extensions.compactions),
                "approval_reviewers": list(active.registration.extensions.approval_reviewers),
            }
        return self.store.describe(package) | {
            "status": "active" if active else "disabled",
            "contributions": contributions,
        }

    async def publish_source(
        self,
        source: str,
        owner: str | None,
        ref: str | None,
        subdirectory: str | None,
        *,
        update: bool,
        preview: bool,
    ) -> JsonObject:
        materializer = PluginSourceMaterializer(
            source_provider(source, ref=ref, subdirectory=subdirectory)
        )
        materialized = await asyncio.to_thread(materializer.__enter__)
        try:
            path = materialized.root
            owner = owner or self.store.metadata(path).get("name") or Path(source.rstrip("/")).stem
            if preview:
                return {"name": owner} | check_package(path)
            if update:
                await self.update(owner, path)
            else:
                self.install(path, owner)
            return self.describe(self.store.get(owner))
        finally:
            materializer.__exit__(None, None, None)

    def install(self, path: Path, owner: str) -> None:
        self.store.install(path, owner)

    def _track(self, task: asyncio.Task[None], path: Path) -> None:
        self.retiring[task] = path
        task.add_done_callback(self._retired)

    def _discard_after_readers(self, path: Path) -> None:
        readers = [t for t, p in self.retiring.items() if p == path]
        if not readers:
            self.store.discard(path)
            return

        async def discard() -> None:
            try:
                await asyncio.gather(*readers, return_exceptions=True)
            finally:
                self.store.discard(path)

        self._track(asyncio.create_task(discard()), path)

    async def _publish(self, owner: str, package: Package | None) -> None:
        updated = self.packages.copy()
        previous = updated.pop(owner, None)
        loaded = await self._load(package) if self.started and package and package.enabled else None
        if loaded:
            updated[owner] = loaded
        try:
            catalog = Catalog(self, updated)
            if package:
                self.store.save(package)
            else:
                self.store.remove(self.store.get(owner))
        except BaseException:
            if loaded:
                await loaded.stack.aclose()
            raise
        self.packages, self.catalog = updated, catalog
        if previous:
            self._track(asyncio.create_task(self._retire(previous)), previous.path)

    async def configure(
        self,
        owner: str,
        *,
        enabled: bool | None = None,
        config: JsonObject | None = None,
        credentials: JsonObject | None = None,
    ) -> bool:
        async with self.lock:
            current = self.store.get(owner)
            package = replace(current, enabled=current.enabled if enabled is None else enabled)
            if credentials is not None:
                package = replace(package, credentials=credentials)
            if config is not None or credentials is not None or enabled:
                package = self.store.configured(
                    package, current.config if config is None else config
                )
            if package == current:
                return False
            await self._publish(owner, package)
            return True

    async def update(self, owner: str, path: Path) -> None:
        async with self.lock:
            current = self.store.get(owner)
            target = self.store.prepare(path, owner)
            try:
                package = replace(current, path=target)
                if package.enabled or package.config or package.credentials:
                    package = self.store.configured(package, package.config)
                await self._publish(owner, package)
            except BaseException:
                self.store.discard(target)
                raise
            self._discard_after_readers(current.path)

    async def remove(self, owner: str) -> None:
        async with self.lock:
            current = self.store.get(owner)
            await self._publish(owner, None)
            self._discard_after_readers(current.path)

    def configuration(self, owner: str) -> JsonObject:
        return self.store.configuration(owner)

    def preview(self, owner: str, config: JsonObject, credentials: JsonObject) -> JsonObject:
        return self.store.preview(owner, config, credentials)

    async def collect(self) -> list[str]:
        async with self.lock:
            keep = {p.path for p in self.store.list()} | set(self.retiring.values())
            removed = []
            for path in self.store.packages.iterdir():
                if path.is_dir() and path not in keep:
                    self.store.discard(path)
                    removed.append(path.name)
            return removed

    async def restart(self, owner: str) -> None:
        async with self.lock:
            current = self.store.get(owner)
            if not current.enabled:
                raise ValueError("Enable the plugin before restarting it")
            await self._publish(owner, current)
