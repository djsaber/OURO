"""Measure fresh-process imports and a ready headless TUI without user data or network."""

import argparse
import json
import platform
import subprocess
import sys
from pathlib import Path
from time import perf_counter

_SAMPLE = """
import asyncio
import json
import os
import tempfile
from pathlib import Path
from time import perf_counter

started = perf_counter()
import ouro.cli.main
from ouro.tui.app import OuroTuiApp
from ouro.tui.workspace.composer.input import Composer
from ouro.server.client import EngineClient
imported = perf_counter()
phases = {}

async def sample():
    with tempfile.TemporaryDirectory(prefix="ouro-startup-") as home:
        # Skill discovery also inspects profile directories outside OURO_HOME.
        os.environ["USERPROFILE"] = os.environ["HOME"] = home
        began = perf_counter()
        # Leave the engine alive through mounting, before the first window request.
        client = await EngineClient.connect(Path(home), idle_timeout=1.5)
        pid = client.endpoint.pid
        connected = perf_counter()
        phases["engine_connect_ms"] = (connected - began) * 1000
        app = OuroTuiApp(home=home, client=client)
        constructed = perf_counter()
        phases["app_construct_ms"] = (constructed - connected) * 1000
        bootstrap = app.client.start

        async def measured_bootstrap():
            began = perf_counter()
            try:
                return await bootstrap()
            finally:
                phases["bootstrap_ms"] = (perf_counter() - began) * 1000

        app.client.start = measured_bootstrap
        async with client, app.run_test(size=(120, 40)):
            await app.workers.wait_for_complete(
                [worker for worker in app.workers if worker.name == "tui-start"]
            )
            assert client.endpoint.pid == pid, "engine restarted while mounting the TUI"
            assert not app.query_one(Composer).disabled
            assert app.focused is app.query_one(Composer)
            interactive = perf_counter()
            await app.screen.wait_for_refresh()
            ready = perf_counter()
        async with asyncio.timeout(10):
            while (Path(home) / "engine.json").exists():
                await asyncio.sleep(0.025)
    return {
        "source_root": str(Path(ouro.__file__).resolve().parent.parent),
        **phases,
        "import_ms": (imported - started) * 1000,
        "mount_to_interactive_ms": (interactive - constructed) * 1000,
        "interactive_ms": (interactive - started) * 1000,
        "headless_ready_ms": (ready - started) * 1000,
    }

print(json.dumps(asyncio.run(sample())))
"""


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=5)
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="Checkout to measure")
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat must be positive")
    print(json.dumps({"platform": platform.platform(), "python": platform.python_version()}))
    for index in range(args.repeat):
        started = perf_counter()
        result = subprocess.run(
            [sys.executable, "-X", "utf8", "-c", _SAMPLE],
            cwd=args.root,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        sample = json.loads(result.stdout)
        if Path(sample["source_root"]).resolve() != args.root.resolve():
            raise RuntimeError(f"startup imported a different checkout: {sample['source_root']}")
        print(
            json.dumps(
                {
                    "sample": index + 1,
                    **sample,
                    "process_and_shutdown_ms": (perf_counter() - started) * 1000,
                }
            ),
            flush=True,
        )


if __name__ == "__main__":
    main()
