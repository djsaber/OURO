"""Measure the files required to dispatch an additional SDK hook at input admission."""

import asyncio
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
POINT = "before_input_enqueue"


def add_hook(package: Path) -> None:
    for path in (package / "sdk/plugins/__init__.py", package / "kernel/ports/extensions.py"):
        source = path.read_text(encoding="utf-8")
        anchor = '    "on_input",'
        assert source.count(anchor) == 1
        path.write_text(source.replace(anchor, f'{anchor}\n    "{POINT}",'), encoding="utf-8")
    sessions = package / "app/sessions/__init__.py"
    source = sessions.read_text(encoding="utf-8")
    anchor = "        item = await self._admit(session, item)"
    assert source.count(anchor) == 1
    invocation = (
        "\n        with closing(self.host.snapshot()) as snapshot:"
        "\n            async for _, decision in HookRunner().decisions("
        f'\n                snapshot, "{POINT}", session, item.payload'
        "\n            ):"
        '\n                if reason := decision.get("deny"):'
        "\n                    raise ConflictError(str(reason))"
    )
    sessions.write_text(source.replace(anchor, anchor + invocation), encoding="utf-8")


async def exercise(root: Path) -> None:
    import ouro
    from ouro.bootstrap import build_engine
    from ouro.kernel.errors import ConflictError
    from ouro.kernel.session import QueuedInput, SessionMeta, SessionUiMeta

    assert Path(ouro.__file__).resolve().parent == root / "ouro"
    plugin = root / "admission-probe"
    plugin.mkdir()
    (plugin / "plugin.py").write_text(
        "from ouro.sdk.plugins import Hook, PluginRegistration\n"
        "async def check(session, payload):\n"
        "    return {'deny': 'queue is closed'} if payload['text'] == 'deny' else None\n"
        "def register(ctx):\n"
        f"    return PluginRegistration(hooks=(Hook('{POINT}', check),))\n",
        encoding="utf-8",
    )
    async with build_engine(root / "home") as engine:
        engine.plugins.host.install(plugin, "admission-probe")
        await engine.plugins.configure("admission-probe", enabled=True)
        sid = engine.sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id
        try:
            await engine.sessions.enqueue(sid, QueuedInput({"text": "deny"}))
        except ConflictError as error:
            assert str(error) == "queue is closed"
        else:
            raise AssertionError("Hook failed to intercept input before storage")
        assert not engine.sessions.query.list_queued_inputs(sid)
        await engine.sessions.enqueue(sid, QueuedInput({"text": "allow"}))
        assert len(engine.sessions.query.list_queued_inputs(sid)) == 1


def main() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        package = root / "ouro"
        original = ROOT / "ouro"
        shutil.copytree(original, package, ignore=shutil.ignore_patterns("__pycache__"))
        add_hook(package)
        files = sorted(
            p.relative_to(root).as_posix()
            for p in package.rglob("*.py")
            if p.read_bytes() != (original / p.relative_to(package)).read_bytes()
        )
        assert len(files) <= 3, files
        shutil.copyfile(__file__, root / "hook_probe.py")
        subprocess.run([sys.executable, "hook_probe.py", "--exercise"], cwd=root, check=True)
        print(json.dumps({"changed_files": files, "count": len(files), "dispatch": "passed"}))


if __name__ == "__main__":
    if sys.argv[1:] == ["--exercise"]:
        asyncio.run(exercise(Path.cwd()))
    else:
        main()
