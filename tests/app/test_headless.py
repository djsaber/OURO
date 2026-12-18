import subprocess
import sys


def test_engine_runs_without_the_tui(tmp_path):
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import asyncio
import sys

for name in ("ouro.tui", "textual", "rich"):
    sys.modules[name] = None
from pathlib import Path
from ouro.bootstrap import build_engine
from ouro.kernel.session import SessionMeta, SessionUiMeta, QueuedInput

async def run():
    async with build_engine(Path(sys.argv[1])) as engine:
        session = engine.sessions.create(SessionMeta(), SessionUiMeta())
        await engine.sessions.enqueue(session.meta.session_id, QueuedInput({"text": "Hello"}))
        assert (await engine.serve_one()).status == "completed"


asyncio.run(run())
""",
            str(tmp_path),
        ],
        check=True,
        timeout=30,
    )
