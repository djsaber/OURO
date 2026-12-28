"""Serve one engine home until all windows and running work are idle."""

import argparse
import asyncio
import os
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path

from ouro.bootstrap import build_engine

from .discovery import Endpoint, publish, try_lock, write_startup_error
from .http import EngineServer


async def serve(home: Path, idle_timeout: float | None) -> None:
    with try_lock(home / "engine.lock") as owner:
        if not owner:
            return
        path = home / "engine.json"
        with suppress(OSError):
            (home / "engine.error").unlink(missing_ok=True)
        started = False
        try:
            async with (
                build_engine(home) as engine,
                EngineServer(engine, idle_timeout=idle_timeout) as server,
            ):
                endpoint = Endpoint(
                    os.getpid(),
                    "127.0.0.1",
                    server.port,
                    server.token,
                    datetime.now(UTC).isoformat(),
                )
                publish(path, endpoint)
                started = True
                await server.wait_idle()
        except Exception as exc:
            if not started:
                with suppress(OSError):
                    write_startup_error(home, exc)
            raise
        finally:
            path.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--idle-timeout", type=float, default=30)
    args = parser.parse_args(argv)
    asyncio.run(serve(args.home.expanduser().resolve(), args.idle_timeout or None))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
