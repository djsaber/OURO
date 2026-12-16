import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AsyncExitStack, closing
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from functools import partial
from pathlib import Path
from types import MappingProxyType
from typing import Protocol

from ouro.kernel.context import CompactionRecord, PreparedRequest
from ouro.kernel.delegation import require_unreserved_tool_name
from ouro.kernel.driver import (
    DriverFinished,
    DriverResume,
    DriverSuspended,
    RunDriver,
    RunDriverContext,
)
from ouro.kernel.errors import ConflictError
from ouro.kernel.message import public_message
from ouro.kernel.ports.extensions import (
    CommandSpec,
    CompactionStrategy,
    HookPoint,
    HookRegistration,
    SessionModeSpec,
    SkillPackage,
    StandaloneCommandSpec,
)
from ouro.kernel.ports.provider import ModelProviderFactory, ProviderUsage, StreamChunk
from ouro.kernel.ports.tools import ToolRuntimePort, ToolWait
from ouro.kernel.provider_input import provider_tool
from ouro.kernel.session import SessionSnapshot
from ouro.kernel.tool import ToolCallRecord, ToolDefinition, ToolOutcomeRecord
from ouro.kernel.values import Json, JsonObject, new_id
from ouro.sdk import plugins as sdk

from .loader import InProcessPythonLoader
from .sources import PluginSourceMaterializer, source_provider
from .store import Package, PluginStore, check_package


def request_view(request: PreparedRequest) -> sdk.ModelRequest:
    return sdk.ModelRequest(
        request.header.request_id,
        request.header.model_route,
        request.system_prompt,
        tuple(asdict(public_message(m)) for frame in request.frames for m in frame.messages),
        tuple(deepcopy(provider_tool(t)) for t in request.tools),
    )


class Provider:
    def __init__(self, stream: sdk.Provider, options: JsonObject) -> None:
        self.options = options
        self.handler = stream

    async def stream(self, request: PreparedRequest) -> AsyncIterator[StreamChunk]:
        view = request_view(request)
        options = deepcopy(self.options)
        events = self.handler(
            replace(view, model=str(options.get("model") or view.model), options=options)
        )
        origin: JsonObject = {
            "model": options.get("model") or view.model,
            "provider": options.get("provider_id") or view.model,
            "endpoint": options.get("endpoint_id"),
        }
        try:
            async for item in events:
                yield StreamChunk(
                    item.kind,
                    item.text,
                    origin | (item.detail or {}) if item.kind == "done" else item.detail,
                    ProviderUsage(**item.usage) if item.usage else None,
                )
        finally:
            if close := getattr(events, "aclose", None):
                await close()


class DriverAPI:
    def __init__(self, context: RunDriverContext) -> None:
        self._context: RunDriverContext | None = context

    @property
    def context(self) -> RunDriverContext:
        if self._context is None:
            raise RuntimeError("The driver invocation has ended")
        return self._context

    def close(self) -> None:
        self._context = None

    async def request_model(
        self, *, prompt: str = "", tools: tuple[str, ...] | None = None
    ) -> sdk.Response:
        reply = await self.context.request_model(prompt=prompt, tools=tools)
        return sdk.Response(reply.response_id, reply.text, bool(reply.tool_calls))

    async def execute_model_tools(self, response_id: str, *, checkpoint: Json) -> sdk.Batch:
        result = await self.context.execute_model_tools(response_id, checkpoint=checkpoint)
        return sdk.Batch(result.suspended, tuple(asdict(r) for r in result.results))

    async def execute_tools(self, calls: tuple[sdk.Call, ...], *, checkpoint: Json) -> sdk.Batch:
        batch_id = new_id()
        batch = tuple(
            ToolCallRecord(batch_id, c.call_id, i, c.name, c.arguments) for i, c in enumerate(calls)
        )
        result = await self.context.execute_tools(batch, checkpoint=checkpoint)
        return sdk.Batch(result.suspended, tuple(asdict(r) for r in result.results))


async def drive(
    driver: sdk.Driver, context: RunDriverContext, resume: DriverResume | None
) -> DriverFinished | DriverSuspended:
    state = (
        sdk.Resume(resume.checkpoint, tuple(asdict(r) for r in resume.results)) if resume else None
    )
    with closing(DriverAPI(context)) as api:
        result = await driver(api, state)
    return (
        DriverFinished(result.text, result.response_id)
        if isinstance(result, sdk.Finished)
        else DriverSuspended()
    )


async def compact(handler: sdk.CompactionStrategy, request: PreparedRequest) -> CompactionRecord:
    header = request.header
    epoch = header.context["epoch"]
    assert isinstance(epoch, int)
    return CompactionRecord(
        str(header.context["session_id"]),
        epoch,
        request.frames[-1].messages[-1].message_id,
        await handler(request_view(request)),
    )


class MCPTools(ToolRuntimePort, Protocol):
    def definitions(self) -> Mapping[str, ToolDefinition]: ...
    def revision(self) -> int: ...


class MCPConnection(Protocol):
    def __call__(
        self, owner: str, servers: tuple[sdk.MCP, ...], stack: AsyncExitStack
    ) -> Awaitable[MCPTools]: ...


@dataclass(frozen=True, slots=True)
class NativeTools:
    definitions: Callable[[], dict[str, ToolDefinition]]
    runtimes: Callable[[Mapping[str, ToolDefinition]], Mapping[str, ToolRuntimePort]]
    revision: Callable[[], object] = lambda: 0


@dataclass(frozen=True, slots=True)
class NativeModels:
    routes: Mapping[str, ModelProviderFactory]
    resolve: Callable[[str, Mapping[str, ModelProviderFactory]], ModelProviderFactory]


@dataclass(frozen=True, slots=True)
class NativeCatalog:
    tools: NativeTools
    providers: NativeModels
    skills: tuple[SkillPackage, ...]
    compactions: Mapping[str, CompactionStrategy]
    tokens: Callable[[str, str], int | None]
    permission: Callable[[SessionSnapshot, ToolDefinition], sdk.Permission]
    mcp: MCPConnection
    instructions: Callable[[str | None], str]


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

    def permission(
        self, session: SessionSnapshot, call: ToolCallRecord, definition: ToolDefinition
    ) -> sdk.Permission:
        if self.host.packages.get(self.owner) is not self.package:
            return "deny"
        return self.runtime.permission(session, call, definition)

    async def invoke(
        self, session: SessionSnapshot, call: ToolCallRecord, *, answer: JsonObject | None
    ) -> ToolOutcomeRecord | ToolWait:
        return await self.runtime.invoke(session, call, answer=answer)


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
            permission_mode=tool.permission,
            permission_control=tool.permission_control,
            batch_behavior="exclusive"
            if tool.exclusive
            else "parallel"
            if tool.parallel
            else "serial",
            resumable=tool.resumable,
            ptc_by_default=tool.ptc_by_default,
            identity=f"{owner}:{tool.name}",
            supports_unattended=tool.supports_unattended,
            source="extension",
            owner_id=owner,
        )

    def permission(
        self, session: SessionSnapshot, call: ToolCallRecord, definition: ToolDefinition
    ) -> sdk.Permission:
        live = self.host.catalog.tools.get(call.tool_name)
        if (
            self.host.packages.get(self.owner) is not self.package
            or live is None
            or live.binding != definition.binding
        ):
            return "deny"
        return self.host.native.permission(session, live)

    async def invoke(
        self, session: SessionSnapshot, call: ToolCallRecord, *, answer: JsonObject | None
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
                    self.add(tools, name, replace(definition, owner_id=owner))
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
        self.runtimes.update(host.native.tools.runtimes(tools))
        self.tools = MappingProxyType(tools)
        self.commands = MappingProxyType(commands)
        self.skills = tuple(skills)
        self.modes = MappingProxyType(modes)
        self.hooks = tuple(sorted(hooks, key=lambda h: h.priority))
        self.providers = MappingProxyType(providers)
        self.drivers = MappingProxyType(drivers)
        self.compactions = MappingProxyType(compactions)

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
            meta.interaction_mode,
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

    async def start(self) -> None:
        async with self.lock:
            if self.started:
                return
            loaded = {}
            self.startup_diagnostics = self.store.recover_settings()
            try:
                for package in self.store.list():
                    if package.enabled:
                        loaded[package.owner_id] = await self._load(package)
                catalog = Catalog(self, loaded)
            except BaseException:
                for instance in reversed(loaded.values()):
                    await instance.stack.aclose()
                raise
            self.packages, self.catalog = loaded, catalog
            self.started = True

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
        expected_revision: str | None = None,
        credentials: JsonObject | None = None,
    ) -> bool:
        async with self.lock:
            current = self.store.get(owner)
            if expected_revision is not None and current.revision != expected_revision:
                raise ConflictError("Plugin configuration changed while editing")
            package = replace(current, enabled=current.enabled if enabled is None else enabled)
            if credentials is not None:
                package = replace(package, credentials=credentials)
            if config is not None or credentials is not None or enabled:
                package = self.store.configured(
                    package, current.config if config is None else config
                )
            if package == current:
                return False
            await self._publish(owner, replace(package, revision=new_id()))
            return True

    async def update(self, owner: str, path: Path) -> None:
        async with self.lock:
            current = self.store.get(owner)
            target = self.store.prepare(path, owner)
            try:
                package = replace(current, path=target, revision=new_id())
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

    def preview(
        self, owner: str, config: JsonObject, credentials: JsonObject, revision: str | None = None
    ) -> JsonObject:
        return self.store.preview(owner, config, credentials, revision)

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
