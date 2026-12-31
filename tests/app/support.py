from functools import partial

from ouro.app.context import ContextBuilder
from ouro.app.context.media import MediaProjection
from ouro.app.context.programmatic import ProgramDirectory
from ouro.app.events import EventBus
from ouro.app.execution.engine import RunEngine, SessionScheduler
from ouro.app.execution.limits import RunLimits
from ouro.app.execution.pipeline import TurnPipeline
from ouro.app.execution.tools import ToolBatchExecutor
from ouro.app.sessions import Sessions
from ouro.app.sessions.attachments import InputFiles
from ouro.kernel.context import CompactionRecord
from ouro.kernel.permissions import AuthorizationRequirement
from ouro.kernel.ports.extensions import SkillPackage
from ouro.kernel.ports.provider import ProviderStreamEvent, ToolCallDelta
from ouro.kernel.ports.tools import ResolvedToolCall
from ouro.kernel.session import SessionMeta, SessionUiMeta
from ouro.kernel.tool import ToolOutcomeRecord
from ouro.tools.builtin import builtin_run_code_definition


def program_directory(overrides=None):
    return ProgramDirectory(builtin_run_code_definition(), overrides or {})


class ModelStub:
    model_identity = {}
    input_modalities = frozenset()
    context_budget = None
    supports_inline_system_messages = False
    contextual_media = False


class Script(ModelStub):
    def __init__(self, *rounds):
        self.rounds = list(rounds)
        self.requests = []

    async def stream(self, request):
        self.requests.append(request)
        for chunk in self.rounds.pop(0):
            yield chunk


class Snapshot:
    compaction_strategies = ("test.compaction",)

    def __init__(self, host):
        self.host = host
        self.tools = dict(host.tools)
        self.skills = (SkillPackage("Review", "Review code", "/skills/review/SKILL.md"),)
        self.commands = {}
        self.hooks = tuple(host.hooks)
        self.closed = False

    def hooks_for(self, point, *, active_modes):
        assert not self.closed
        return tuple(h for h in self.hooks if h.point == point)

    def get_provider(self, route):
        return lambda options: self.host.provider

    def get_mode(self, mode_id):
        return self.host.modes.get(mode_id)

    def tool_runtime(self, name):
        return None

    def get_driver(self, driver_id):
        return self.host.drivers[driver_id]

    def get_compaction(self, strategy_id):
        return self.host.compact

    def get_approval_reviewer(self, reviewer_id):
        return self.host.reviewers.get(reviewer_id)

    def close(self):
        assert not self.closed
        self.host.leases -= 1
        self.closed = True


class Host:
    def __init__(self, provider):
        self.provider = provider
        self.tools = {}
        self.hooks = []
        self.modes = {}
        self.drivers = {}
        self.reviewers = {}
        self.leases = 0
        self.compactions = []

    def snapshot(self):
        self.leases += 1
        return Snapshot(self)

    async def compact(self, request):
        self.compactions.append(request)
        return CompactionRecord(
            request.header.context["session_id"],
            request.header.context["epoch"],
            request.frames[-1].messages[-1].message_id,
            "summary",
        )


class Runtime:
    def __init__(self):
        self.invocations = []
        self.policy: AuthorizationRequirement = "allow"

    def requirement(self, session, call, definition) -> AuthorizationRequirement:
        return self.policy

    def authorize(self, session, call, definition) -> ResolvedToolCall | None:
        return ResolvedToolCall(
            requirement=self.requirement(session, call, definition),
            file_scope=None,
            invoke=partial(self._invoke, session),
        )

    async def _invoke(self, session, call, answer):
        return await self.invoke(session, call, answer=answer)

    async def invoke(self, session, call, *, answer):
        self.invocations.append((call, answer))
        return ToolOutcomeRecord(
            call.batch_id, call.tool_call_id, call.attempt, {"content": call.tool_name}
        )


class Harness:
    def __init__(self, store, host, runtime):
        self.store = store
        self.host = host
        self.runtime = runtime
        self.events = EventBus()
        self.scheduler = SessionScheduler()
        self.context = ContextBuilder(
            store.ledger,
            store.query,
            "Instructions",
            MediaProjection(store.resources),
        )
        files = InputFiles(store.resources, lambda path: path.open("rb"))
        self.pipeline = TurnPipeline(
            store.ledger,
            store.query,
            RunLimits(store.usage),
            self.context,
            ToolBatchExecutor(store.ledger, store.query, runtime, store.tool_history),
            files,
        )
        self.engine = RunEngine(self.events, host.snapshot, self.pipeline, self.scheduler)
        from functools import partial

        from ouro.skills import SkillDirectory
        from ouro.skills.activation import activate_skills

        self.sessions = Sessions(
            store.ledger,
            store.query,
            self.events,
            host.snapshot,
            self.scheduler.wake,
            files,
            store.resources.release_prepared,
            partial(activate_skills, SkillDirectory(store._db.home)),
        )

    def create(self):
        return self.sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id


def tool_call(name, identity="call", index=0):
    return ProviderStreamEvent(
        "tool_call_delta",
        tool_call_delta=ToolCallDelta(
            name_delta=name, id_delta=identity, index=index, arguments_delta="{}"
        ),
    )


def reply(text="done"):
    return [ProviderStreamEvent("text_delta", text=text), ProviderStreamEvent("done")]
