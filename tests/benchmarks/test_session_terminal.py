from dev.benchmarks import session_terminal
from ouro.adapters.sqlite import SQLiteStore
from ouro.kernel.session import SessionListQuery


def test_seed_history_is_visible_in_an_existing_catalog(tmp_path):
    with SQLiteStore(tmp_path) as store:
        assert store.query.list_sessions(SessionListQuery()) == []
        sid = session_terminal.seed(tmp_path, 3)
        [entry] = store.query.list_sessions(SessionListQuery())
        assert entry.session_id == sid
        assert entry.meta.namespace == "default"
        assert entry.message_count == 3
        assert store.query.get_session(sid).state.active_run_id is None
        assert [m.text[:9] for m in store.query.list_messages(sid).messages] == [
            "History 1",
            "History 2",
            "History 3",
        ]


async def test_terminal_benchmark_drives_two_model_rounds_on_the_shared_engine(
    tmp_path, monkeypatch
):
    from ouro.server.discovery import publish
    from tests.server.test_engine_server import windows

    class Terminal:
        def __init__(self, *, client, resume_session_id):
            self.client, self.sid = client, resume_session_id

        async def run_async(self):
            receipt = await self.client.request(
                "POST", f"/v1/sessions/{self.sid}/inputs", payload={"text": "Begin."}
            )
            result = await self.client.follow_input(self.sid, receipt["input_id"])
            assert result["run"]["status"] == "completed", result
            assert result["final_text"].startswith("Synthetic tool finished.")
            page = await self.client.request("GET", f"/v1/sessions/{self.sid}/messages")
            assert [m["role"] for m in page["messages"]].count("tool_result") == 1

    async with windows(tmp_path, None) as (_, _, client, _):
        publish(tmp_path / "engine.json", client.endpoint)
        monkeypatch.setattr(session_terminal, "OuroTuiApp", Terminal)
        await session_terminal.launch(tmp_path, 0, 2, 0)
