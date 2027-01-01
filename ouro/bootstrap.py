"""Construct a local engine and its process-scoped resources."""

import logging
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from copy import copy
from dataclasses import asdict, dataclass, field
from functools import partial
from pathlib import Path
from shutil import rmtree
from types import MappingProxyType
from typing import TYPE_CHECKING

from ouro.adapters.monty import MontyRuntime, require_runtime
from ouro.auth.credentials import CredentialService
from ouro.auth.driver_contracts import AuthDriver
from ouro.auth.operations import ProviderAuthService
from ouro.auth.store import FileCredentialStore
from ouro.config.agents import AgentDefinitionsConfigManager
from ouro.config.prompts import PromptConfigManager
from ouro.config.provider_models import ProviderRuntimeOptions
from ouro.config.provider_settings import ProviderSettings
from ouro.config.providers.manager import ProviderConfigManager
from ouro.config.runtime import RuntimeSettingsResolver
from ouro.kernel.delegation import AgentDefinition
from ouro.kernel.driver import RunDriver
from ouro.kernel.errors import ConfigError
from ouro.kernel.host_tools import AGENT_CONTROL_TOOL_NAMES
from ouro.kernel.ports.extensions import (
    ApprovalReviewer,
    CompactionStrategy,
    HookPoint,
    HookRegistration,
    SessionModeSpec,
)
from ouro.kernel.ports.provider import ModelProviderBuilder, ModelProviderFactory
from ouro.kernel.ports.tools import ToolRuntimePort
from ouro.kernel.redaction import redact_text
from ouro.kernel.request_context import ProviderRequestContext
from ouro.kernel.tool import ToolDefinition
from ouro.kernel.values import new_id
from ouro.local import resolve_home
from ouro.local.locks import FileAccessLock
from ouro.local.processes.commands import run_process
from ouro.mcp.configuration import MCPConfigStore
from ouro.provider_routing import (
    BUILTIN_SERVICE_POLICIES,
    ConfiguredProviders,
    authenticated_adapter_builder,
    local_auth_drivers,
    provider_bindings,
)
from ouro.skills.activation import activate_skills
from ouro.skills.context import SkillDirectory
from ouro.skills.management import SkillManagement, WorkspaceSkills

if TYPE_CHECKING:
    from ouro.adapters.plugins.host import Catalog
    from ouro.adapters.plugins.store import PluginStore
    from ouro.app.engine import OuroEngine
    from ouro.kernel.ports.provider import ProviderCheckResult


@dataclass(slots=True)
class NativeRegistry:
    definitions: Callable[[], dict[str, ToolDefinition]]
    runtimes: Callable[[Mapping[str, ToolDefinition]], Mapping[str, ToolRuntimePort]]
    revision: Callable[[], object]
    providers: Mapping[str, ModelProviderFactory]
    resolve: Callable[[str, Mapping[str, ModelProviderBuilder]], ModelProviderFactory]
    reviewers: Mapping[str, ApprovalReviewer]
    _view: EngineSnapshot | None = field(default=None, init=False)

    def snapshot(self, catalog: Catalog) -> EngineSnapshot:
        revision = self.revision()
        cached = self._view
        if cached is None or cached.catalog is not catalog or revision != cached.revision:
            cached = self._view = EngineSnapshot(self, catalog, revision)
        # Only the lease is reader-local. The cache never pins a retiring package.
        reader = copy(cached)
        catalog.acquire()
        return reader

    def validate(self, catalog: Catalog) -> set[str]:
        reserved = {name for name, tool in self.definitions().items() if tool.source != "mcp"}
        clashes = (reserved & catalog.tools.keys()) | (
            self.providers.keys() & catalog.providers.keys()
            | self.reviewers.keys() & catalog.approval_reviewers.keys()
        )
        if clashes:
            raise ValueError(f"duplicate contribution: {min(clashes)}")
        return reserved


class EngineSnapshot:
    """Pin a plugin generation and a read-only native tool inventory for one reader."""

    def __init__(self, native: NativeRegistry, catalog: Catalog, revision: object) -> None:
        self.catalog = catalog
        self.revision = revision
        tools = native.definitions()
        for name in tools.keys() & catalog.tools.keys():
            logging.getLogger(__name__).warning(
                "Ignoring conflicting user MCP tool %s owned by plugin %s",
                name,
                catalog.tools[name].owner_id,
            )
        self.tools = MappingProxyType({**tools, **catalog.tools})
        self.runtimes = MappingProxyType({**native.runtimes(self.tools), **catalog.runtimes})
        self.resolve = native.resolve
        self.providers = native.providers
        self.reviewers = MappingProxyType({**native.reviewers, **catalog.approval_reviewers})
        self.skills = catalog.skills
        self.compaction_strategies = tuple(catalog.compactions)
        self.approval_reviewers = tuple(self.reviewers)
        self.commands = catalog.commands
        self.closed = False

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.catalog.release()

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
        return self.runtimes.get(name)

    def get_provider(self, protocol: str) -> ModelProviderFactory:
        if protocol in self.providers:
            return self.providers[protocol]
        return self.resolve(protocol, self.catalog.providers)

    def get_driver(self, driver_id: str) -> RunDriver:
        return self.catalog.drivers[driver_id]

    def get_compaction(self, strategy_id: str) -> CompactionStrategy:
        return self.catalog.compactions[strategy_id]

    def get_approval_reviewer(self, reviewer_id: str) -> ApprovalReviewer | None:
        return self.reviewers.get(reviewer_id)


def build_engine(
    home: Path | None = None,
    *,
    providers: Mapping[str, ModelProviderFactory] | None = None,
    agents: Mapping[str, AgentDefinition] | None = None,
) -> OuroEngine:
    from ouro.adapters.plugins.host import ExtensionHost
    from ouro.adapters.sqlite import SESSION_ACCESS_LOCK, SQLiteStore
    from ouro.app.agents import Agents, AgentTools
    from ouro.app.agents.delegation import AgentConfiguration
    from ouro.app.agents.recovery import Recovery
    from ouro.app.context import ContextBuilder
    from ouro.app.context.media import MediaProjection
    from ouro.app.engine import OuroEngine
    from ouro.app.events import EventBus
    from ouro.app.execution.engine import RunEngine, SessionScheduler
    from ouro.app.execution.limits import RunLimits
    from ouro.app.execution.pipeline import TurnPipeline
    from ouro.app.execution.programmatic import Programs
    from ouro.app.execution.reviewers import BUILTIN_RULES_REVIEWER_ID, RuleApprovalReviewer
    from ouro.app.execution.tools import ToolBatchExecutor
    from ouro.app.plugins import Plugins
    from ouro.app.sessions import Sessions
    from ouro.app.sessions.attachments import InputFiles
    from ouro.app.sessions.reading import SessionTools
    from ouro.app.settings import Settings
    from ouro.app.tasks import Tasks
    from ouro.engine_settings import EngineSettings, SessionPolicy, agent_profiles
    from ouro.mcp.manager import MCPManager
    from ouro.mcp.models import MCPServerConfig, plugin_server_id
    from ouro.mcp.runtime import MCPRuntimeResource
    from ouro.sdk.plugins import MCP
    from ouro.tools.builtin import builtin_agent_tool_definitions, builtin_run_code_definition
    from ouro.tools.builtin.sessions import builtin_session_tools
    from ouro.tools.engine import EngineTools
    from ouro.tools.policy import ToolPolicies
    from ouro.tools.registry import ToolRegistry
    from ouro.tools.schema import tool_argument_error

    root = resolve_home(home).resolve()
    stack = AsyncExitStack()
    local = ExitStack()
    stack.callback(local.close)
    try:
        # Embedded and shared engines can coexist. Only session replacement is exclusive.
        local.enter_context(FileAccessLock(root / SESSION_ACCESS_LOCK))
        store = local.enter_context(SQLiteStore(root))
        settings = EngineSettings(RuntimeSettingsResolver(root, check_ptc=require_runtime))
        prompts = PromptConfigManager(root)
        skills = WorkspaceSkills(SkillDirectory(root))
        credentials = CredentialService(FileCredentialStore(root))
        stack.push_async_callback(credentials.close)
        routes = ConfiguredProviders(
            root,
            build=authenticated_adapter_builder(
                credentials, local_auth_drivers(()), BUILTIN_SERVICE_POLICIES
            ),
        )
        stack.push_async_callback(routes.close)
        profiles = AgentDefinitionsConfigManager(root)

        current_profiles = partial(agent_profiles, profiles, agents)
        events = EventBus()
        scheduler = SessionScheduler()

        registry = ToolRegistry.with_builtins()
        run_code = builtin_run_code_definition()
        mcp = MCPRuntimeResource.from_config(root, registry)
        stack.push_async_callback(mcp.close)

        policies = ToolPolicies(settings.resolver, mcp)

        delegation = Agents(
            store.delegations,
            store.ledger,
            store.query,
            store.usage,
            scheduler,
            events,
            AgentConfiguration(
                current_profiles,
                policies.requirement,
                redact_text,
            ),
            store.resources,
        )

        runtime = EngineTools(
            registry, delegation.requirement, settings.tool_context, validate_arguments=False
        )

        session_tools = builtin_session_tools()
        reader = SessionTools(store.query, delegation.requirement)

        def tools() -> dict[str, ToolDefinition]:
            controls = builtin_agent_tool_definitions(*current_profiles())
            return runtime.definitions() | controls | session_tools

        def runtimes(catalog: Mapping[str, ToolDefinition]) -> Mapping[str, ToolRuntimePort]:
            control = AgentTools(delegation, catalog, engine.interrupt_agent)
            return {
                **dict.fromkeys(AGENT_CONTROL_TOOL_NAMES.intersection(catalog), control),
                **dict.fromkeys(session_tools, reader),
            }

        async def connect(
            owner: str, servers: tuple[MCP, ...], stack: AsyncExitStack
        ) -> EngineTools:
            remote_registry = ToolRegistry(owner_id=owner)
            manager = MCPManager(registry=remote_registry)
            stack.push_async_callback(manager.close)
            for server in servers:
                # Revalidate a private snapshot in case the plugin mutated its config.
                config = MCP(server.name, dict(server.config)).config
                server_config = MCPServerConfig.model_validate(
                    config
                    | {"server_id": plugin_server_id(owner, server.name), "name": server.name}
                )
                manager.configure(server_config)
                record = await manager.start(server_config.server_id)
                if record.status != "connected":
                    raise ValueError(f"MCP server {server.name} did not start")
            return EngineTools(
                remote_registry,
                delegation.requirement,
                settings.tool_context,
                validate_arguments=False,
            )

        packages = plugin_store(root)

        def revision() -> object:
            try:
                stamp = profiles.file.revision()
            except ConfigError:
                return runtime.revision(), "unreadable"
            return runtime.revision(), stamp

        native = NativeRegistry(
            tools,
            runtimes,
            revision,
            MappingProxyType(dict(providers or {})),
            routes.resolve,
            {BUILTIN_RULES_REVIEWER_ID: RuleApprovalReviewer()},
        )
        host = ExtensionHost(
            packages,
            tokens=store.usage.bound_tokens,
            requirement=delegation.requirement,
            mcp=connect,
            validate=native.validate,
        )

        def capabilities() -> EngineSnapshot:
            return native.snapshot(host.current_catalog())

        session_policy = SessionPolicy(delegation, prompts, routes, settings)
        context = ContextBuilder(
            store.ledger,
            store.context_query,
            session_policy.system_prompt,
            MediaProjection(store.resources),
            compaction=settings.compaction_settings,
            available=delegation.available,
            workspace_skills=skills.available,
        )

        executor = ToolBatchExecutor(
            store.ledger,
            store.query,
            runtime,
            store.tool_history,
            max_concurrency=settings.tool_concurrency,
            argument_error=tool_argument_error,
            reviewer_settings=settings.reviewer_settings,
        )
        files = InputFiles(store.resources, lambda path: path.open("rb"))
        pipeline = TurnPipeline(
            store.ledger,
            store.query,
            RunLimits(store.usage, delegation.root_limit),
            context,
            executor,
            files,
            settings.consume_batch,
            Programs(
                lambda: MontyRuntime(
                    max_output_chars=settings.resolver.snapshot().tool_execution.max_output_chars
                ),
                partial(settings.program_directory, run_code),
            ),
        )
        runs = RunEngine(events, capabilities, pipeline, scheduler, session_policy.budget)
        sessions = Sessions(
            store.ledger,
            store.query,
            events,
            capabilities,
            scheduler.wake,
            files,
            store.resources.release_prepared,
            partial(activate_skills, skills.directory),
        )
        plugins = Plugins(host, store.ledger, store.query, runs, events, store.usage)
        engine = OuroEngine(
            sessions,
            runs,
            plugins,
            Recovery(delegation, runs),
            Tasks(store.tasks, store.ledger, store.query, runs),
            Settings(
                settings,
                store.query,
                capabilities,
                routes.invocation,
                mcp,
                policies.catalog,
                skills,
            ),
            stack.aclose,
            mcp.start,
        )
        return engine
    except BaseException:
        local.close()
        raise


@asynccontextmanager
async def open_provider_auth(
    home: str | Path | None = None,
    *,
    drivers: tuple[AuthDriver, ...] = (),
) -> AsyncGenerator[ProviderAuthService]:
    """Own login operations and managed credentials for one local host."""
    root = resolve_home(home)
    credentials = CredentialService(FileCredentialStore(root))
    try:
        service = ProviderAuthService(
            partial(provider_bindings, ProviderConfigManager(root)),
            credentials,
            local_auth_drivers(drivers),
        )
        try:
            yield service
        finally:
            await service.close()
    finally:
        await credentials.close()


async def check_wire_provider(home: Path, options: ProviderRuntimeOptions) -> ProviderCheckResult:
    async with AsyncExitStack() as resources:
        credentials = CredentialService(FileCredentialStore(home))
        resources.push_async_callback(credentials.close)
        build = authenticated_adapter_builder(
            credentials, local_auth_drivers(()), BUILTIN_SERVICE_POLICIES
        )
        adapter = build(options)
        if close := getattr(adapter.provider, "close", None):
            resources.push_async_callback(close)
        return await adapter.provider.check_connection(
            adapter.model,
            request_context=ProviderRequestContext(
                {"session.id": new_id("check"), "request.purpose": "connection_check"}
            ),
        )


def plugin_store(home: Path) -> PluginStore:
    from ouro.adapters.plugins.store import PluginStore
    from ouro.local.io import read_text_atomic
    from ouro.local.locks import FileMutationLock
    from ouro.local.permissions import publish_private_json

    builtins = Path(__file__).parent / "builtin_plugins"
    return PluginStore(
        home,
        {n: builtins / n for n in ("goal", "plan", "agent_context")},
        FileAccessLock,
        FileMutationLock,
        publish_private_json,
        read_text_atomic,
    )


async def maintain_plugin_data(
    home: Path, owner: str, argv: list[str] | None, timeout: float = 300
) -> dict:
    store = plugin_store(home)
    directory = store.private_directory(owner)
    with FileAccessLock(store.root / "locks" / owner, exclusive=True):
        if any(p.enabled for p in store.list() if p.owner_id == owner):
            raise ValueError(f"Disable the plugin before maintaining its data: {owner}")
        if argv is None:
            if directory.exists():
                rmtree(directory)
            return {"plugin_id": owner, "plugin_status": "disabled", "action": "purge_data"}
        if not directory.is_dir():
            raise ValueError(f"Plugin data directory does not exist: {owner}")
        result = await run_process(argv, cwd=directory, timeout_seconds=timeout)
        return {
            "plugin_id": owner,
            "status": "ok" if result.returncode == 0 and not result.timed_out else "failed",
            **asdict(result),
        }


@dataclass(frozen=True)
class LocalSettings:
    models: ProviderSettings
    execution: RuntimeSettingsResolver
    prompts: PromptConfigManager
    agents: AgentDefinitionsConfigManager
    mcp: MCPConfigStore
    skills: SkillManagement


def build_configuration(
    root: str | Path | None = None, *, workspace: str | Path | None = "."
) -> LocalSettings:
    """Assemble local configuration use cases without starting an execution runtime."""
    from ouro.config import ProviderTemplateStore

    providers = ProviderConfigManager(root)
    return LocalSettings(
        models=ProviderSettings(ProviderTemplateStore(root), providers),
        execution=RuntimeSettingsResolver(root, check_ptc=require_runtime),
        prompts=PromptConfigManager(root),
        agents=AgentDefinitionsConfigManager(root),
        mcp=MCPConfigStore(root),
        skills=SkillManagement(
            SkillDirectory(resolve_home(root).resolve()),
            Path(workspace).expanduser().resolve() if workspace is not None else None,
        ),
    )
