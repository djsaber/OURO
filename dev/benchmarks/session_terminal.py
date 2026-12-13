"""Run a synthetic streaming conversation in a shared local engine."""

import argparse
import asyncio
from pathlib import Path

from ouro.adapters.sqlite import SQLiteStore
from ouro.kernel.message import MessageRecord
from ouro.kernel.run import RunRecord
from ouro.kernel.session import SessionMeta, SessionUiMeta
from ouro.server.client import EngineClient
from ouro.tui.app import OuroTuiApp

PLUGIN = "terminal-benchmark"


def seed(home: Path, count: int) -> str:
    with SQLiteStore(home) as store:
        session = store.ledger.create_session(
            SessionMeta(model_route="terminal", workspace=str(home), approval_mode="auto"),
            SessionUiMeta(f"Synthetic {count} messages" if count else "Synthetic conversation"),
        )
        sid = session.meta.session_id
        if count:
            messages = tuple(
                MessageRecord(
                    "assistant" if i % 2 else "user",
                    f"History {i + 1}. " + "Synthetic **evidence**. " * 8,
                )
                for i in range(count)
            )
            run = store.ledger.start_run(
                sid, RunRecord(sid, 0), consumed_input_ids=(), messages=messages
            )
            store.ledger.finish_run(sid, run.transition("completed"))
        return sid


async def launch(home: Path, count: int, deltas: int, interval_ms: float) -> None:
    async with await EngineClient.connect(home) as client:
        if PLUGIN not in {p["name"] for p in await client.request("GET", "/v1/plugins")}:
            await client.publish_plugin(
                str(Path(__file__).with_name("terminal_provider")), owner=PLUGIN
            )
        await client.request(
            "PATCH",
            f"/v1/plugins/{PLUGIN}",
            enabled=True,
            config={"deltas": deltas, "interval_ms": interval_ms},
        )
        sid = seed(home, count)
        await OuroTuiApp(client=client, resume_session_id=sid).run_async()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--deltas", type=int, default=400)
    parser.add_argument("--interval-ms", type=float, default=25)
    parser.add_argument("--seed-history", type=int, default=0)
    args = parser.parse_args()
    if args.deltas < 1 or args.interval_ms < 0 or args.seed_history < 0:
        parser.error("Deltas must be positive and both the interval and history count nonnegative.")
    asyncio.run(launch(args.home.resolve(), args.seed_history, args.deltas, args.interval_ms))


if __name__ == "__main__":
    main()
