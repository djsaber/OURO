import asyncio

import pytest

from ouro.config import ProviderConfigManager
from ouro.providers import FauxProvider
from ouro.providers.engine import EngineProvider
from ouro.serialization.input import InputContent
from ouro.serialization.provider import ModelMetadata, ProviderStreamEvent, RuntimeAdapter
from ouro.tui.app import OuroTuiApp
from ouro.tui.workspace.conversation.history import ConversationHistory
from ouro.tui.workspace.conversation.view import ConversationView
from tests.tui.helpers import release_on_exit, run_ready_app, wait_for_history_render, wait_until


class SummaryProvider:
    provider_id = "faux"

    def __init__(self, outcome):
        self.outcome = outcome
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def stream(self, *, model, messages, system_prompt="", tools=None, request_context=None):
        yield ProviderStreamEvent(type="text_delta", text="Visible answer.")
        self.started.set()
        await self.release.wait()
        if self.outcome == "failed":
            raise ValueError("Test provider failure")
        yield ProviderStreamEvent(type="done")


def summaries(app):
    return [
        entry.run for entry in app.query_one(ConversationHistory).entries if entry.kind == "run"
    ]


async def submit(client, sid, text):
    receipt = await client.request("POST", f"/v1/sessions/{sid}/inputs", payload={"text": text})
    return await client.follow_input(sid, receipt["input_id"])


@pytest.mark.parametrize("execution", ["composer", "other_window"])
@pytest.mark.parametrize("outcome", ["completed", "failed", "aborted"])
async def test_live_run_summary_matches_reloaded_history(
    window_client, tmp_path, execution, outcome
):
    provider = SummaryProvider(outcome)
    settings = ProviderConfigManager(tmp_path)
    local = settings.create_provider(
        display_name="Local",
        provider_type="custom",
        protocol="openai-chat-completions",
        base_url="http://localhost",
    )
    endpoint = settings.create_endpoint(
        local.provider_id, model_id="provider-model", display_name="Friendly model"
    )
    settings.set_default_route(local.provider_id, endpoint.endpoint_id)
    model = ModelMetadata(
        model_id="provider-model", provider_id=local.provider_id, endpoint_id=endpoint.endpoint_id
    )
    owner = await window_client(tmp_path, EngineProvider(RuntimeAdapter(provider, model)))
    viewer = await window_client(tmp_path)
    sid = (await owner.request("POST", "/v1/sessions", title="Summary parity"))["meta"][
        "session_id"
    ]
    app = OuroTuiApp(client=viewer)
    async with run_ready_app(app, size=(100, 30)) as pilot, release_on_exit(provider.release):
        await app.workspace.sessions.open_session(sid)
        if execution == "composer":
            app.workspace.inputs.submit_run(InputContent(text="Show the answer"), "follow_up")
        else:
            await owner.request(
                "POST", f"/v1/sessions/{sid}/inputs", payload={"text": "Show the answer"}
            )
        await asyncio.wait_for(provider.started.wait(), 5)
        assert summaries(app) == []
        rid = (await owner.request("GET", f"/v1/sessions/{sid}"))["state"]["active_run_id"]
        if outcome == "aborted":
            await owner.request(
                "POST", f"/v1/sessions/{sid}/runs/{rid}/abort", reason="Test interruption"
            )
        else:
            provider.release.set()
        await wait_until(lambda: bool(summaries(app)), pilot, description="terminal run summary")
        live = summaries(app)
        assert len(live) == 1
        assert live[0].status == outcome
        assert live[0].model == "Friendly model"
        assert live[0].duration_seconds is not None
        record = await owner.request("GET", f"/v1/sessions/{sid}/runs/{rid}")
        assert record["checkpoint"]["endpoint_id"] == endpoint.endpoint_id
        await app.workspace.sessions.open_session(sid)
        assert summaries(app) == live


async def test_observer_keeps_each_run_summary_before_the_next_runs_content(
    window_client, tmp_path
):
    owner = await window_client(tmp_path, configured=True, wire=FauxProvider())
    sid = (await owner.request("POST", "/v1/sessions", title="Two completed runs"))["meta"][
        "session_id"
    ]
    app = OuroTuiApp(client=await window_client(tmp_path))
    async with run_ready_app(app, size=(100, 30)) as pilot:
        await app.workspace.sessions.open_session(sid)
        run_ids = []
        async with app.state.session.surface_lock:
            for prompt in ("First answer", "Second answer"):
                result = await submit(owner, sid, prompt)
                run_ids.append(result["run"]["run_id"])
        await wait_until(lambda: len(summaries(app)) >= 2, pilot, description="both summaries")
        entries = app.query_one(ConversationHistory).entries
        assert [run.run_id for run in summaries(app)] == run_ids
        for run_id in run_ids:
            positions = [index for index, entry in enumerate(entries) if entry.run_id == run_id]
            assert len(positions) >= 2
            assert entries[positions[-1]].kind == "run"
        first_summary = next(
            i
            for i, entry in enumerate(entries)
            if entry.kind == "run" and entry.run_id == run_ids[0]
        )
        second_content = next(i for i, entry in enumerate(entries) if entry.run_id == run_ids[1])
        assert first_summary < second_content


async def test_run_status_reconciles_existing_summary_without_reloading(tmp_path, window_client):
    provider = SummaryProvider("failed")
    provider.release.set()
    owner = await window_client(tmp_path, configured=True, wire=provider)
    sid = (await owner.request("POST", "/v1/sessions"))["meta"]["session_id"]
    result = await submit(owner, sid, "A saved answer")
    rid = result["run"]["run_id"]
    app = OuroTuiApp(client=await window_client(tmp_path), resume_session_id=sid)
    async with run_ready_app(app, size=(100, 30)) as pilot:
        await wait_for_history_render(pilot)
        assert summaries(app)[0].status == "failed"
        history = app.query_one(ConversationHistory)
        provider.outcome = "completed"
        result = await owner.request("POST", f"/v1/sessions/{sid}/continue")
        assert result["run"]["run_id"] == rid
        await wait_until(
            lambda: len(summaries(app)) == 1 and summaries(app)[0].status == "completed",
            pilot,
            description="continued run summary",
        )
        await wait_for_history_render(pilot)
        assert app.query_one(ConversationHistory) is history
        assert summaries(app)[0].error is None
        entries = history.entries
        await app.query_one(ConversationView).sync_run_summary(summaries(app)[0])
        assert history.entries == entries
