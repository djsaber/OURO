"""Construct a local engine and its process-scoped resources."""

import hashlib
import json
import secrets
from collections.abc import AsyncGenerator, Mapping
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from dataclasses import asdict, dataclass, replace
from functools import partial
from pathlib import Path
from shutil import rmtree
from typing import TYPE_CHECKING

from ouro.adapters.monty import MontyRuntime, require_runtime
from ouro.auth.credentials import CredentialService
from ouro.auth.driver_contracts import AuthDriver
from ouro.auth.operations import ProviderAuthService
from ouro.auth.store import FileCredentialStore
from ouro.config.agents import GENERAL_AGENT_DEFINITION, AgentDefinitionsConfigManager
from ouro.config.credentials import CredentialResolver
from ouro.config.execution_settings import ExecutionSettings
from ouro.config.prompts import PromptConfigManager
from ouro.config.provider_models import ProviderRuntimeOptions, is_plugin_protocol
from ouro.config.provider_settings import ProviderSettings
from ouro.config.providers.manager import ProviderConfigManager
from ouro.config.reasoning import REASONING_REQUEST
from ouro.config.runtime import RuntimeSettings, RuntimeSettingsResolver
from ouro.config.views import ConfigurationOverview
from ouro.kernel.context import compose_system_prompt
from ouro.kernel.delegation import AGENT_CONTROL_TOOL_NAMES, AgentDefinition
from ouro.kernel.errors import ConfigError
from ouro.kernel.permissions import (
    PermissionMode,
    resolve_tool_permission,
)
from ouro.kernel.ports.extensions import SkillPackage
from ouro.kernel.ports.provider import ModelProviderFactory
from ouro.kernel.ports.tools import ToolRuntimePort
from ouro.kernel.redaction import redact_text
from ouro.kernel.request_context import ProviderRequestContext
from ouro.kernel.run import RunBudget
from ouro.kernel.session import SessionSnapshot
from ouro.kernel.tool import ToolDefinition
from ouro.kernel.values import JsonObject, new_id
from ouro.local import resolve_home
from ouro.local.locks import FileAccessLock
from ouro.local.processes.commands import run_process
from ouro.mcp.settings import MCPSettings
from ouro.provider_routing import (
    BUILTIN_SERVICE_POLICIES,
    authenticated_adapter_builder,
    local_auth_drivers,
    provider_bindings,
)
from ouro.skills import available_skills
from ouro.skills.context import SkillDirectory
from ouro.skills.management import SkillManagement

if TYPE_CHECKING:
    from ouro.adapters.plugins.store import PluginStore
    from ouro.app.engine import OuroEngine
    from ouro.serialization.provider import ProviderCheckResult, RuntimeAdapter


class EngineSettings:
    def __init__(self, resolver: RuntimeSettingsResolver) -> None:
        self.resolver = resolver

    def read(self) -> JsonObject:
        return self.resolver.file.read()

    def update(self, values: JsonObject) -> JsonObject:
        with self.resolver.file.edit() as settings:
            settings.update(values)
            RuntimeSettings.model_validate(settings)
        return settings


class ConfiguredProviders:
    def __init__(self, home: Path, credentials: CredentialService) -> None:
        self.endpoints = ProviderConfigManager(home)
        self.build = authenticated_adapter_builder(
            credentials, local_auth_drivers(()), BUILTIN_SERVICE_POLICIES
        )
        self.adapters: dict[str, RuntimeAdapter] = {}
        self.resources = AsyncExitStack()
        self.key = secrets.token_bytes(32)
        self.invocations: dict[str, tuple[ProviderRuntimeOptions, str | None]] = {}

    def invocation(self, route: str, overrides: JsonObject, prompt: str | None) -> str:
        provider, _, endpoint = route.partition("/")
        values: JsonObject = {}
        if route != "default":
            values["provider_id"] = provider
            if endpoint and "provider_id" not in overrides:
                values["endpoint_id"] = endpoint
        options = ProviderRuntimeOptions.model_validate(values | overrides)
        if prompt is None and options.model_fields_set <= {"provider_id", "endpoint_id"}:
            return "/".join(filter(None, (options.provider_id, options.endpoint_id))) or "default"
        identity = json.dumps(
            [options.model_dump(mode="json", exclude_unset=True), prompt], sort_keys=True
        )
        key = (
            "@invocation/"
            + hashlib.blake2b(identity.encode(), key=self.key, digest_size=16).hexdigest()
        )
        self.invocations[key] = options, prompt
        return key

    def prompt_override(self, route: str | None) -> str | None:
        return (
            self.invocations[route][1] if route in self.invocations and route is not None else None
        )

    def resolve(
        self, route: str, extensions: Mapping[str, ModelProviderFactory]
    ) -> ModelProviderFactory:
        provider_id, _, endpoint_id = route.partition("/")
        selected = (
            ProviderRuntimeOptions()
            if route == "default"
            else ProviderRuntimeOptions(provider_id=provider_id, endpoint_id=endpoint_id or None)
        )
        if route.startswith("@invocation/"):
            if route not in self.invocations:
                raise ConfigError("Temporary provider options expired when the engine stopped")
            selected, _prompt = self.invocations[route]
        options = self.endpoints.resolve_runtime_options(selected)
        if options.protocol and is_plugin_protocol(options.protocol):
            factory = extensions.get(options.protocol)
            if factory is None:
                raise ConfigError(f"Provider protocol is unavailable: {options.protocol}")
            config = options.model_dump(
                mode="json", exclude_none=True, exclude={"credential_ref", "api_key_env"}
            )
            if options.credential_ref:
                config["api_key"] = CredentialResolver().resolve(options.credential_ref)
            return lambda request: factory(config | request)
        from ouro.providers.engine import EngineProvider
        from ouro.serialization.provider import ModelMetadata, RuntimeAdapter

        key = options.model_dump_json()
        if key not in self.adapters:
            adapter = self.build(options)
            if close := getattr(adapter.provider, "close", None):
                self.resources.push_async_callback(close)
            self.adapters[key] = adapter
        adapter = self.adapters[key]

        def provider(request: JsonObject) -> EngineProvider:
            reasoning = request.get("reasoning")
            current = (
                adapter.with_reasoning(REASONING_REQUEST.validate_python(reasoning))
                if reasoning
                else adapter
            )
            overrides = {
                k: request[k] for k in ("temperature", "max_output_tokens") if k in request
            }
            if overrides:
                current = RuntimeAdapter(
                    current.provider,
                    ModelMetadata.model_validate(current.model.model_dump() | overrides),
                )
            return EngineProvider(current)

        return provider

    async def close(self) -> None:
        await self.resources.aclose()
        self.adapters.clear()


def build_engine(
    home: Path | None = None,
    *,
    providers: Mapping[str, ModelProviderFactory] | None = None,
    agents: Mapping[str, AgentDefinition] | None = None,
) -> OuroEngine:
    from ouro.adapters.plugins.host import ExtensionHost, NativeCatalog, NativeModels, NativeTools
    from ouro.adapters.plugins.instructions import AgentInstructionLoader
    from ouro.adapters.sqlite import SESSION_ACCESS_LOCK, SQLiteStore
    from ouro.app.agents import Agents, AgentTools
    from ouro.app.agents.delegation import AgentConfiguration
    from ouro.app.agents.recovery import Recovery
    from ouro.app.context import ContextBuilder
    from ouro.app.context.media import MediaProjection
    from ouro.app.context.programmatic import ProgramDirectory
    from ouro.app.context.summary import CompactionSettings
    from ouro.app.engine import OuroEngine
    from ouro.app.events import EventBus
    from ouro.app.execution.engine import RunEngine, SessionScheduler
    from ouro.app.execution.limits import RunLimits
    from ouro.app.execution.pipeline import TurnPipeline
    from ouro.app.execution.programmatic import Programs
    from ouro.app.execution.tools import ToolBatchExecutor
    from ouro.app.plugins import Plugins
    from ouro.app.sessions import Sessions
    from ouro.app.sessions.attachments import InputFiles
    from ouro.app.settings import Settings
    from ouro.app.tasks import Tasks
    from ouro.mcp.manager import MCPManager
    from ouro.mcp.models import MCPServerConfig
    from ouro.mcp.runtime import MCPRuntimeResource
    from ouro.sdk.plugins import MCP
    from ouro.tools.base import ToolExecutionContext
    from ouro.tools.builtin import builtin_agent_tool_definitions, builtin_run_code_definition
    from ouro.tools.engine import EngineTools
    from ouro.tools.registry import ToolRegistry
    from ouro.tools.schema import tool_argument_error

    root = (home or Path.home() / ".ouro").expanduser().resolve()
    stack = AsyncExitStack()
    local = ExitStack()
    stack.callback(local.close)
    try:
        # Embedded and shared engines can coexist. Only session replacement is exclusive.
        local.enter_context(FileAccessLock(root / SESSION_ACCESS_LOCK))
        store = local.enter_context(SQLiteStore(root))
        settings = EngineSettings(RuntimeSettingsResolver(root))
        prompts = PromptConfigManager(root)
        skill_directory = SkillDirectory(root)
        credentials = CredentialService(FileCredentialStore(root))
        stack.push_async_callback(credentials.close)
        routes = ConfiguredProviders(root, credentials)
        stack.push_async_callback(routes.close)
        model_routes = NativeModels(providers or {}, routes.resolve)
        profiles = AgentDefinitionsConfigManager(root)
        policy_at_start = profiles.snapshot().runtime.spawn_policy

        def agent_definitions() -> Mapping[str, AgentDefinition]:
            if agents is not None:
                return agents
            current = profiles.snapshot()
            return {
                d.agent_id: d.snapshot()
                for d in (GENERAL_AGENT_DEFINITION, *current.definitions)
                if d.agent_id not in current.disabled_agent_ids
            }

        events = EventBus()
        scheduler = SessionScheduler()

        def configured_permission(
            session: SessionSnapshot, definition: ToolDefinition
        ) -> PermissionMode:
            permissions = settings.resolver.snapshot().permissions
            return resolve_tool_permission(
                definition.permission_mode,
                session.meta.approval_mode,
                permission_control=definition.permission_control,
                override=permissions.tools.get(definition.name)
                or (permissions.plugins.get(definition.owner_id) if definition.owner_id else None),
            )

        delegation = Agents(
            store.delegations,
            store.ledger,
            store.query,
            store.usage,
            scheduler,
            events,
            AgentConfiguration(
                agent_definitions,
                policy_at_start,
                configured_permission,
                redact_text,
            ),
            store.resources,
        )
        registry = ToolRegistry.with_builtins()
        run_code = builtin_run_code_definition()
        mcp = MCPRuntimeResource.from_config(root, registry)
        stack.push_async_callback(mcp.close)

        def tool_context(session: SessionSnapshot) -> ToolExecutionContext:
            return ToolExecutionContext(
                workspace=session.meta.workspace,
                max_output_chars=settings.resolver.snapshot().tool_execution.max_output_chars,
            )

        runtime = EngineTools(registry, delegation.permission, tool_context)

        def tools() -> dict[str, ToolDefinition]:
            controls = builtin_agent_tool_definitions(agent_definitions(), policy_at_start)
            return runtime.definitions() | controls

        def runtimes(catalog: Mapping[str, ToolDefinition]) -> Mapping[str, ToolRuntimePort]:
            control = AgentTools(delegation, catalog)
            return dict.fromkeys(AGENT_CONTROL_TOOL_NAMES.intersection(catalog), control)

        async def connect(
            owner: str, servers: tuple[MCP, ...], stack: AsyncExitStack
        ) -> EngineTools:
            remote_registry = ToolRegistry()
            manager = MCPManager(registry=remote_registry)
            stack.push_async_callback(manager.close)
            for server in servers:
                server_config = MCPServerConfig.model_validate(
                    server.config | {"server_id": owner + "-" + server.name, "name": server.name}
                )
                manager.configure(server_config)
                record = await manager.start(server_config.server_id)
                if record.status != "connected":
                    raise ValueError(f"MCP server {server.name} did not start")
            return EngineTools(
                remote_registry,
                lambda session, tool: delegation.permission(session, replace(tool, owner_id=owner)),
                tool_context,
            )

        instructions = AgentInstructionLoader(ouro_home=root)

        packages = plugin_store(root)

        def skills(
            workspace: str | None, declared: tuple[SkillPackage, ...]
        ) -> tuple[SkillPackage, ...]:
            directory = skill_directory.with_declarations(declared)
            _, catalog = directory.inspect(workspace, include_disabled=False)
            return available_skills(catalog) + tuple(s for s in declared if not s.owner_id)

        native = NativeCatalog(
            NativeTools(tools, runtimes, lambda: (runtime.revision(), profiles.file.revision())),
            model_routes,
            (),
            {},
            store.usage.bound_tokens,
            delegation.permission,
            connect,
            instructions.render,
        )
        host = ExtensionHost(packages, native)
        policy = settings.resolver.snapshot()

        def program_directory() -> ProgramDirectory | None:
            ptc = settings.resolver.snapshot().tool_execution.ptc
            if not ptc.enabled:
                return None
            require_runtime()
            return ProgramDirectory(run_code, ptc.tools)

        def system_prompt(session: SessionSnapshot) -> str:
            link = delegation.authority(session)
            prompt = prompts.snapshot().config
            return "\n\n".join(
                filter(
                    None,
                    (
                        compose_system_prompt(
                            prompt.resolve_system_prompt(
                                routes.prompt_override(session.meta.model_route)
                            ),
                            prompt.additional_system_prompt,
                        ),
                        link.definition.get("system_prompt") if link else None,
                    ),
                )
            )

        def budget(session: SessionSnapshot) -> RunBudget | None:
            link = delegation.authority(session)
            return link.budget if link else settings.resolver.snapshot().run_budget

        def compaction_settings() -> CompactionSettings:
            config = settings.resolver.snapshot().compaction
            selection = config.model
            route = (
                f"{selection.provider_id}/{selection.endpoint_id}"
                if selection.has_dedicated_endpoint
                else "default"
                if selection.use_default_model
                else None
            )
            options = selection.model_dump(
                mode="json",
                include={"temperature", "max_output_tokens", "reasoning"},
                exclude_none=True,
            )
            return CompactionSettings(
                config.strategy_id, config.fallback_strategy_id, config.policy, route, options
            )

        context = ContextBuilder(
            store.ledger,
            store.context_query,
            system_prompt,
            MediaProjection(store.resources),
            compaction=compaction_settings,
            available=delegation.available,
            workspace_skills=skills,
        )
        concurrency = (
            policy.tool_execution.max_concurrency
            if policy.tool_execution.mode != "sequential"
            else 1
        )
        executor = ToolBatchExecutor(
            store.ledger,
            store.query,
            runtime,
            store.tool_history,
            max_concurrency=concurrency,
            argument_error=tool_argument_error,
        )
        files = InputFiles(store.resources, lambda path: path.open("rb"))
        pipeline = TurnPipeline(
            store.ledger,
            store.query,
            RunLimits(store.usage, delegation.root_limit),
            context,
            executor,
            files,
            policy.queued_inputs.consumption_mode,
            Programs(
                lambda: MontyRuntime(
                    max_output_chars=settings.resolver.snapshot().tool_execution.max_output_chars
                ),
                program_directory,
            ),
        )
        runs = RunEngine(events, host, pipeline, scheduler, budget)
        sessions = Sessions(
            store.ledger,
            store.query,
            events,
            host,
            scheduler.wake,
            files,
            store.resources.release_prepared,
        )
        plugins = Plugins(host, store.ledger, store.query, runs, events, store.usage)
        return OuroEngine(
            sessions,
            runs,
            plugins,
            Recovery(delegation, runs),
            Tasks(store.tasks, store.ledger, store.query, runs),
            Settings(settings, store.query, host, skills, routes.invocation, mcp),
            stack.aclose,
            mcp.start,
        )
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
    from ouro.local.permissions import restrict_to_user

    builtins = Path(__file__).parent / "builtin_plugins"
    return PluginStore(
        home,
        {n: builtins / n for n in ("goal", "plan", "agent_context")},
        FileAccessLock,
        restrict_to_user,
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
            return {"plugin_id": owner, "status": "disabled", "action": "purge_data"}
        if not directory.is_dir():
            raise ValueError(f"Plugin data directory does not exist: {owner}")
        result = await run_process(argv, cwd=directory, timeout_seconds=timeout)
        return {
            "plugin_id": owner,
            "status": "succeeded" if result.returncode == 0 and not result.timed_out else "failed",
            **asdict(result),
        }


@dataclass(frozen=True)
class LocalSettings:
    models: ProviderSettings
    execution: ExecutionSettings
    mcp: MCPSettings
    skills: SkillManagement

    def overview(self) -> ConfigurationOverview:
        return ConfigurationOverview(
            config_path=str(self.models.providers.root / "config" / "config.json"),
            providers=self.models.provider_catalog(),
            prompt=self.execution.system_prompt(),
            permissions=self.execution.permission_config(),
            tool_execution=self.execution.tool_execution_config(),
            queued_inputs=self.execution.queued_input_config(),
            run_budget=self.execution.run_budget_config(),
            agents=self.execution.agent_runtime_config(),
            compaction=self.execution.compaction_config(),
            skills=self.skills.policy(diagnostics=False),
            mcp=self.mcp.mcp_catalog(),
        )


def build_configuration(
    root: str | Path | None = None, *, workspace: str | Path | None = "."
) -> LocalSettings:
    """Assemble local configuration use cases without starting an execution runtime."""
    from ouro.config import (
        AgentDefinitionsConfigManager,
        CompactionConfigManager,
        PermissionConfigManager,
        PromptConfigManager,
        ProviderConfigManager,
        ProviderTemplateStore,
        QueuedInputConfigManager,
        RunBudgetConfigManager,
        ToolExecutionConfigManager,
    )
    from ouro.config.skills import SkillConfigManager
    from ouro.mcp import MCPConfigStore

    providers = ProviderConfigManager(root)
    return LocalSettings(
        models=ProviderSettings(ProviderTemplateStore(root), providers),
        execution=ExecutionSettings(
            providers=providers,
            prompts=PromptConfigManager(root),
            permissions=PermissionConfigManager(root),
            tool_execution=ToolExecutionConfigManager(root, check_ptc=require_runtime),
            queued_inputs=QueuedInputConfigManager(root),
            run_budget=RunBudgetConfigManager(root),
            agents=AgentDefinitionsConfigManager(root),
            compaction=CompactionConfigManager(root),
        ),
        mcp=MCPSettings(MCPConfigStore(root)),
        skills=SkillManagement(
            SkillDirectory(SkillConfigManager(root).root.resolve()),
            Path(workspace).expanduser().resolve() if workspace is not None else None,
        ),
    )
