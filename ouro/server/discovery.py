"""Publish a private endpoint and elect a single process per engine home."""

import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from time import monotonic

from ouro.local.locks import FileAccessLock
from ouro.local.permissions import restrict_to_user

from .transport import send_request


@dataclass(frozen=True, slots=True)
class Endpoint:
    pid: int
    host: str
    port: int
    token: str
    started_at: str

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": "Bearer " + self.token}


@contextmanager
def try_lock(path: Path, *, shared: bool = False) -> Iterator[bool]:
    lock = FileAccessLock(path, exclusive=not shared)
    acquired = lock.acquire()
    try:
        yield acquired
    finally:
        lock.release()


def publish(path: Path, endpoint: Endpoint) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        name = Path(temp.name)
    try:
        restrict_to_user(name)
        name.write_text(json.dumps(asdict(endpoint)), encoding="utf8")
        os.replace(name, path)
    finally:
        name.unlink(missing_ok=True)


async def _probe(home: Path) -> Endpoint | None:
    try:
        endpoint = Endpoint(**json.loads((home / "engine.json").read_text("utf8")))
        if (
            endpoint.host != "127.0.0.1"
            or not isinstance(endpoint.token, str)
            or not endpoint.token.isascii()
            or not endpoint.token.isprintable()
            or type(endpoint.port) is not int
            or not 0 < endpoint.port <= 65535
        ):
            return None
        # Start the health deadline after the caller yields to the event loop.
        await asyncio.sleep(0)
        async with asyncio.timeout(0.1):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as conn:
                conn.setblocking(False)
                await asyncio.get_running_loop().sock_connect(conn, (endpoint.host, endpoint.port))
                status, chunks = await send_request(conn, endpoint.token, "GET", "/health")
                if status != 200:
                    return None
                body = b"".join([chunk async for chunk in chunks])
                return endpoint if json.loads(body) == {"ok": True} else None
    except OSError, ValueError, TypeError:
        return None


async def discover(home: Path, *, idle_timeout: float | None = 30) -> Endpoint:
    home = home.expanduser().resolve()
    deadline = monotonic() + 20
    while monotonic() < deadline:
        if endpoint := await _probe(home):
            return endpoint
        with try_lock(home / "engine.start.lock") as owner:
            if owner:
                if endpoint := await _probe(home):
                    return endpoint
                with try_lock(home / "engine.lock") as available:
                    launch = available
                if not launch:
                    await asyncio.sleep(0.05)
                    continue
                child = subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        "ouro",
                        "_engine",
                        "--home",
                        str(home),
                        "--idle-timeout",
                        str(idle_timeout or 0),
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                    start_new_session=os.name != "nt",
                )
                threading.Thread(target=child.wait, daemon=True).start()
                while monotonic() < deadline:
                    if endpoint := await _probe(home):
                        return endpoint
                    if child.poll() is not None:
                        break
                    await asyncio.sleep(0.025)
                if child.poll() not in (None, 0):
                    raise RuntimeError("local engine exited during startup")
        await asyncio.sleep(0.05)
    raise TimeoutError("local engine did not become ready")
