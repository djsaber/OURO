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
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from time import monotonic

from ouro.kernel.errors import ConfigError
from ouro.kernel.redaction import redact_text
from ouro.local.locks import FileAccessLock
from ouro.local.permissions import restrict_to_user

from .transport import send_request

ENGINE_PROTOCOL = 2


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


def _publish_json(path: Path, data: dict[str, object]) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        name = Path(temp.name)
    try:
        restrict_to_user(name)
        name.write_text(json.dumps(data), encoding="utf8")
        os.replace(name, path)
    finally:
        name.unlink(missing_ok=True)


def publish(path: Path, endpoint: Endpoint) -> None:
    _publish_json(path, asdict(endpoint))


def write_startup_error(home: Path, error: Exception) -> None:
    # Other validators can include the entire input in an exception's text.
    message = str(error).partition(", input_value=")[0]
    _publish_json(
        home / "engine.error",
        {"message": redact_text(message), "config_error": isinstance(error, ConfigError)},
    )


def _consume_startup_error(home: Path) -> Exception:
    path = home / "engine.error"
    message = "local engine exited during startup"
    try:
        data = json.loads(path.read_text("utf8"))
        if isinstance(data, dict):
            if isinstance(detail := data.get("message"), str) and detail:
                message += f": {detail}"
            if data.get("config_error") is True:
                return ConfigError(message)
    except OSError, ValueError:
        pass
    finally:
        with suppress(OSError):
            path.unlink(missing_ok=True)
    return RuntimeError(message)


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
                body = json.loads(b"".join([chunk async for chunk in chunks]))
    except OSError, ValueError, TypeError:
        return None
    if not isinstance(body, dict) or body.get("ok") is not True:
        return None
    if body.get("protocol") != ENGINE_PROTOCOL:
        raise ConfigError(
            f"An incompatible local OURO engine (PID {endpoint.pid}) is running for {home}. "
            "Close other OURO windows or wait for it to stop, then retry."
        )
    return endpoint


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
                (home / "engine.error").unlink(missing_ok=True)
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
                    raise _consume_startup_error(home)
        await asyncio.sleep(0.05)
    raise TimeoutError("local engine did not become ready")
