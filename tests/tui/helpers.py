"""Shared terminal interaction helpers."""

import asyncio
from collections.abc import Callable, Iterable
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Event

from rich.text import Text
from textual.app import App
from textual.content import Content
from textual.geometry import Size
from textual.widget import Widget
from textual.widgets import Input, OptionList, Static
from textual.worker import Worker

from ouro.tui.app import OuroTuiApp
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.composer.popup import CommandPopup
from ouro.tui.workspace.composer.surface import WelcomePanel
from ouro.tui.workspace.conversation.history import ConversationHistory
from ouro.tui.workspace.interactions.bar import InteractionBar
from tests.app.support import ModelStub


class StreamInput(ModelStub):
    def __init__(self):
        self.chunks = asyncio.Queue()

    async def stream(self, request):
        while True:
            chunk = await self.chunks.get()
            yield chunk
            if chunk.type == "done":
                return


def seed_history(home, title, messages, *, workspace=None):
    from ouro.adapters.sqlite import SQLiteStore
    from ouro.kernel.run import RunRecord
    from ouro.kernel.session import SessionMeta, SessionUiMeta

    with SQLiteStore(home) as store:
        session = store.ledger.create_session(
            SessionMeta(workspace=str(workspace or home)), SessionUiMeta(title)
        )
        sid = session.meta.session_id
        if messages:
            run = store.ledger.start_run(
                sid, RunRecord(sid, 0), consumed_input_ids=(), messages=messages
            )
            store.ledger.finish_run(sid, run.transition("completed"))
        return sid


def seed_child(home, *, workspace=None, namespace="default"):
    from ouro.adapters.sqlite import SQLiteStore
    from ouro.kernel.delegation import DelegationRecord
    from ouro.kernel.run import RunRecord
    from ouro.kernel.session import SessionMeta, SessionUiMeta

    with SQLiteStore(home) as store:
        root = store.ledger.create_session(
            SessionMeta(workspace=workspace), SessionUiMeta("Picker root")
        ).meta.session_id
        run = store.ledger.start_run(root, RunRecord(root, 0), consumed_input_ids=(), messages=())
        child_id = "ses_picker_child"
        link = store.delegations.create_delegation(
            DelegationRecord(
                root,
                root,
                run.run_id,
                "picker",
                "Read the notes",
                {"agent_id": "reader", "name": "Reader", "description": "Read the notes"},
                child_session_id=child_id,
            )
        )
        store.ledger.create_session(
            SessionMeta(
                child_id,
                "subagent",
                root,
                root,
                link.delegation_id,
                workspace=workspace,
                namespace=namespace,
            ),
            SessionUiMeta("Picker child"),
        )
        store.ledger.finish_run(root, run.transition("completed"))
        return root, child_id


async def run_conversation(client, text, **metadata):
    sid = (await client.request("POST", "/v1/sessions", **metadata))["meta"]["session_id"]
    receipt = await client.request("POST", f"/v1/sessions/{sid}/inputs", payload={"text": text})
    await client.follow_input(sid, receipt["input_id"])
    return sid


def surface_state(app: App) -> str:
    """Keep timeout failures useful without dumping an entire transcript."""

    workers = [(worker.name, worker.group, worker.state.name) for worker in app.workers]
    focused = app.focused
    session = getattr(getattr(app, "state", None), "session", None)
    projection = getattr(session, "projection", None)
    observation = getattr(session, "observation", None)
    activity = getattr(projection, "activity", None)
    pending = [item.tool_call_id for item in getattr(projection, "pending_interactions", ())]
    bound = getattr(focused, "_interaction", None)
    return (
        f"page={getattr(app.screen, 'page_title', type(app.screen).__name__)!r}, "
        f"focus={focused!r}, pending={pending!r}, "
        f"session={getattr(projection, 'session_id', None)!r}, "
        f"status={getattr(activity, 'status', None)!r}, "
        f"activity={getattr(activity, 'activity', None)!r}, "
        f"applied={getattr(observation, 'applied_position', None)!r}, "
        f"projected={getattr(projection, 'last_sequence', None)!r}, "
        f"bound={getattr(bound, 'tool_call_id', None)!r}, "
        f"disabled={getattr(focused, 'disabled', None)!r}, workers={workers!r}"
    )


async def wait_until(
    predicate: Callable[[], bool],
    pilot,
    *,
    description: str,
    timeout: float = 15.0,
) -> None:
    """Wait for a business outcome; CPU idleness does not imply completed I/O."""

    try:
        async with asyncio.timeout(timeout):
            while not predicate():
                await pilot._wait_for_screen()
                await asyncio.sleep(0.01)
            await pilot._wait_for_screen()
    except TimeoutError:
        raise AssertionError(
            f"Timed out waiting for {description}; {surface_state(pilot.app)}"
        ) from None


async def wait_for_events(*events: asyncio.Event, pilot, description: str) -> None:
    """Await producer handshakes without coupling disk I/O to UI polling.

    These events hold a scenario at a known phase until the test releases it.
    The deadline is a deadlock watchdog, not a model/startup performance budget.
    """

    try:
        async with asyncio.timeout(60):
            await asyncio.gather(*(event.wait() for event in events))
    except TimeoutError:
        raise AssertionError(
            f"Timed out waiting for {description}; "
            f"events={[event.is_set() for event in events]}; {surface_state(pilot.app)}"
        ) from None


def current_menu(app: App) -> ChoiceScreen:
    screen = app.screen
    assert isinstance(screen, ChoiceScreen)
    return screen


def screen_text(app: App) -> str:
    """Read the terminal viewport after clipping and scrolling."""
    return "\n".join(strip.text for strip in app.screen._compositor.render_strips())


def visible_label(widget: Widget) -> str:
    rendered = widget.render()
    assert isinstance(rendered, (Text, Content)), type(rendered)
    return rendered.plain


async def wait_for_screen(
    app: App,
    screen_type: type[ChoiceScreen],
    *,
    title: str,
    timeout: float = 15.0,
) -> None:
    """Wait for the requested page, including mount and its first refresh.

    Returning from an editor restores its parent before persistence completes.
    Use wait_for_menu_action on the parent before asserting a save's outcome.
    """

    try:
        async with asyncio.timeout(timeout):
            while True:
                screen = app.screen
                if (
                    isinstance(screen, screen_type)
                    and screen.page_title == title
                    and screen.is_mounted
                    and len(screen.query("#choice-filter")) == 1
                ):
                    await screen.wait_for_refresh()
                    if screen.page_title == title and app.screen is screen:
                        return
                await asyncio.sleep(0.01)
    except TimeoutError:
        raise AssertionError(f"Timed out waiting for {title}; {surface_state(app)}") from None


async def wait_for_menu_action(pilot, menu: ChoiceScreen, *, timeout: float = 15.0) -> None:
    """Await the parent menu's selection, including child results and persistence.

    Call after submitting or dismissing its child, not while the child still
    needs input. Wait only for this menu's action; session observers and other
    long-lived application workers deliberately remain running.
    """

    await wait_for_worker_group(
        pilot.app, pilot, group=f"choice-selection-{id(menu)}", timeout=timeout
    )


async def wait_for_plugin_command(pilot) -> None:
    """Wait for the composer to dispatch the plugin before looking for its worker."""
    await wait_for_worker_group(pilot.app, pilot, group="composer-command")
    await wait_for_worker_group(pilot.app, pilot, group="plugin-command")


async def wait_for_worker_group(app: App, pilot, *, group: str, timeout: float = 60.0) -> None:
    """Await a finite operation, including I/O, after its UI messages drain.

    As with provider handshakes, the deadline is a hang guard, not an execution
    speed requirement. Completion still needs a separate observation wait
    before asserting the asynchronously delivered transcript.
    """

    try:
        async with asyncio.timeout(timeout):
            await pilot._wait_for_screen()
            workers = tuple(worker for worker in app.workers if worker.group == group)
            await wait_for_workers(app, workers, timeout=timeout)
            await pilot._wait_for_screen()
    except TimeoutError:
        raise AssertionError(
            f"Timed out waiting for worker group {group!r}; {surface_state(app)}"
        ) from None


async def wait_for_workers(app: App, workers: Iterable[Worker], *, timeout: float = 60.0) -> None:
    """Observe an explicit finite set, including the valid empty set.

    Textual's wait_for_complete treats an empty collection as all app workers.
    Observe terminal state before retrieving results so a timeout neither cancels
    application work nor gets swallowed by Worker.wait's cancellation handling.
    The app remains responsible for cancelling its workers during shutdown.
    """

    selected = tuple(workers)
    try:
        async with asyncio.timeout(timeout):
            while any(not worker.is_finished for worker in selected):
                await asyncio.sleep(0.01)
            for worker in selected:
                await worker.wait()
    except TimeoutError:
        pending = [(worker.name, worker.group) for worker in selected if not worker.is_finished]
        raise AssertionError(
            f"Timed out waiting for workers {pending!r}; {surface_state(app)}"
        ) from None


async def wait_for_observed_status(pilot, *, status: str) -> None:
    """Wait for the visible session's status and its content application receipt.

    The producer and the projection can finish before the transcript is frozen.
    Acknowledgement advances only after that entire observation batch is applied.
    """

    app = pilot.app
    subscription = app.state.session.observation
    assert subscription is not None

    session = next(
        item
        for item in await app.client.sessions.list_sessions(include_subagents=True)
        if item.session_id == subscription.session_id
    )
    history = app.query_one(ConversationHistory)

    def applied() -> bool:
        projection = app.state.session.projection
        return (
            projection is not None
            and projection.session_id == subscription.session_id
            and app.state.session.observation is subscription
            and projection.activity.status == status
            and projection.message_sequence >= session.message_count
            and any(
                entry.run is not None
                and entry.run_id == session.recent_run_id
                and entry.run.status == status
                for entry in history.entries
            )
        )

    await wait_until(
        applied,
        pilot,
        description=f"session {subscription.session_id} applied {status} observation",
    )


@asynccontextmanager
async def release_on_exit(*events: asyncio.Event | Event):
    """Release test-owned gates before the enclosing application's shutdown."""

    try:
        yield
    finally:
        for event in events:
            event.set()


async def wait_for_history_render(pilot) -> None:
    """Observe the deferred layout after content has been installed.

    Session activation and load_messages commit entries before rendering them.
    Do not call a render method here: a missing scheduled render should fail.
    """
    history = pilot.app.query_one(ConversationHistory)
    await wait_until(
        lambda: history.render_complete,
        pilot,
        description="installed conversation history to finish rendering",
    )


async def resize_terminal(pilot, width: int, height: int, *, timeout: float = 15.0) -> None:
    """Await applied screen geometry before reading coordinates or clicking.

    Pilot updates the driver's size before Textual dispatches the deferred
    Resize event. Screen.size follows that driver immediately; Screen.region
    comes from the compositor and identifies the layout actually applied.
    """
    size = Size(width, height)
    try:
        async with asyncio.timeout(timeout):
            await pilot.resize_terminal(width, height)
            screen = pilot.app.screen
            while screen.region.size != size:
                await screen.wait_for_refresh()
            await screen.wait_for_refresh()
    except TimeoutError:
        raise AssertionError(
            f"Timed out applying terminal size {size!r}; "
            f"layout={pilot.app.screen.region!r}; {surface_state(pilot.app)}"
        ) from None


async def choose_menu(
    pilot, label: str, *, title: str | None = None, identity: str | None = None
) -> None:
    """Select a menu choice, optionally awaiting the resulting page.

    A reused ChoiceScreen can still show the old page while selection I/O runs.
    Supply its destination title, or explicitly await the business outcome at
    the call site; draining UI messages alone does not complete that operation.
    """

    menu = pilot.app.screen
    search = menu.query_one("#choice-filter", Input)
    if search.display:
        search.value = label
        await pilot.pause()
    elif identity is None:
        identity = next(
            choice.value
            for choice in menu._choices
            if not choice.disabled and menu._list.matches(choice, label.casefold())
        )
    if identity is not None:
        options = menu.query_one(OptionList)
        options.highlighted = options.get_option_index(identity)
        options.focus()
    await pilot.press("enter")
    if title is not None:
        await wait_for_screen(pilot.app, ChoiceScreen, title=title)
    else:
        await pilot._wait_for_screen()


def command_popup_text(popup: CommandPopup) -> Text:
    """Inspect logical menu rows through the same per-line renderer as the screen."""
    rows = (
        Text.assemble(
            *(
                (segment.text, segment.style) if segment.style is not None else segment.text
                for segment in popup._content.render_line(y)
            )
        )
        for y in range(popup._content.row_count)
    )
    return Text("\n").join(rows)


@asynccontextmanager
async def run_ready_app(app, **options):
    """Start a test Host before interacting with its surface.

    Textual's mount/idle boundary does not await application startup I/O. Only
    wait for that worker; live session observers deliberately remain running.
    Tests of startup itself should continue to use App.run_test directly.
    """

    async with app.run_test(**options) as pilot:
        await wait_for_workers(
            app, (worker for worker in app.workers if worker.name == "tui-start")
        )
        await pilot.pause()
        yield pilot


async def _wait_for_active_session(
    app: OuroTuiApp,
    pilot,
    session_id: str,
    *,
    timeout: float = 5.0,
) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while (
        app.client.selection.session_id != session_id
        or app.state.session.projection is None
        or app.state.session.projection.session_id != session_id
        or app.query_one(Composer).disabled
    ):
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError(f"Timed out waiting for active Session {session_id}")
        await asyncio.sleep(0.01)
    await pilot._wait_for_screen()


async def _wait_for_tool_approval(
    app: OuroTuiApp,
    pilot,
    *,
    tool_call_id: str,
    pending_count: int | None = None,
) -> InteractionBar:
    panel = app.query_one(InteractionBar)

    def ready() -> bool:
        projection = app.state.session.projection
        pending = app.state.interaction.pending
        return (
            pending is not None
            and pending.kind == "approval"
            and pending.tool_call_id == tool_call_id
            and (
                pending_count is None
                or (
                    projection is not None and len(projection.pending_interactions) == pending_count
                )
            )
            and panel._interaction == pending
            and panel.ready
            and panel.display
            and not panel.disabled
            and panel.has_focus
        )

    await wait_until(ready, pilot, description=f"interactive approval for {tool_call_id}")
    await app.screen.wait_for_refresh()
    return panel


async def _wait_for_welcome_render(
    app: OuroTuiApp,
    pilot,
    *,
    contains: str,
    timeout: float = 15.0,
) -> WelcomePanel:
    def ready() -> bool:
        matches = list(app.query(WelcomePanel))
        welcome = matches[0] if matches else None
        return (
            welcome is not None
            and welcome.has_class("welcome-page")
            and welcome.page.region.width > 0
            and contains in _welcome_plain_text(welcome)
        )

    await wait_until(ready, pilot, description=f"welcome content: {contains}", timeout=timeout)
    return app.query_one(WelcomePanel)


def _welcome_plain_text(welcome: WelcomePanel) -> str:
    return "\n".join(getattr(widget.render(), "plain", "") for widget in welcome.query(Static))


def _write_skill_plugin(source: Path) -> None:
    skill_dir = source / "skills" / "calendar"
    skill_dir.mkdir(parents=True)
    (source / "pyproject.toml").write_text(
        '[project]\nname = "dev.ouro.tui_skill"\nversion = "1.0.0"\n'
        '[tool.ouro]\ndisplay-name = "TUI Skill"\n',
        encoding="utf-8",
    )
    (source / "plugin.py").write_text(
        "from ouro.sdk.plugins import Capabilities, PluginRegistration, Skill\n"
        "def register(context):\n"
        "    path = context.package_dir / 'skills' / 'calendar'\n"
        "    skill = Skill('calendar', 'Manage calendars.', str(path))\n"
        "    return PluginRegistration(Capabilities(skills=(skill,)))\n",
        encoding="utf-8",
    )
    (skill_dir / "SKILL.md").write_text(
        "---\nname: calendar\ndescription: Manage calendars.\n---\n\nUse calendars.\n",
        encoding="utf-8",
    )


async def attachment_history(home, prompt, name):
    from contextlib import nullcontext
    from io import BytesIO

    from ouro.adapters.sqlite import SQLiteStore
    from ouro.app.sessions.attachments import InputFiles
    from ouro.kernel.session import QueuedInput

    sid = seed_history(home, "Attachments", ())
    with SQLiteStore(home) as store:
        ref = store.resources.put(sid, BytesIO(b"notes"), name=name, media_type="text/plain")
        item = QueuedInput(
            {
                "text": prompt,
                "resource_ids": [ref.resource_id],
                "attachments": [{"kind": "upload", "resource_id": ref.resource_id, "name": name}],
            }
        )
        messages, _ = await InputFiles(store.resources, nullcontext).messages(sid, [item])
    return tuple(messages)
