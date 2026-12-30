"""One event loop owns the HTTP listener, engine, and session subscriptions."""

import asyncio
import hmac
import json
import logging
import secrets
import socket
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import ExitStack, aclosing, suppress
from http import HTTPStatus
from time import monotonic
from typing import Any, BinaryIO, Self
from urllib.parse import parse_qsl, unquote, urlsplit

from pydantic import TypeAdapter

from ouro.app.engine import OuroEngine
from ouro.kernel.cancellation import run_blocking
from ouro.kernel.errors import (
    ConfigError,
    ConflictError,
    MissingRecordError,
    OuroError,
    SkillActivationError,
    TreeMembershipChanged,
)

from .routes import dispatch, visible_resources

encode = TypeAdapter[object](object).dump_json


class EngineServer:
    def __init__(
        self, engine: OuroEngine, *, idle_timeout: float | None = 30, concurrency: int = 4
    ) -> None:
        if idle_timeout is not None and idle_timeout <= 0:
            raise ValueError("idle timeout must be positive")
        self.engine = engine
        self.concurrency = concurrency
        self.idle_timeout = idle_timeout
        self.token = secrets.token_hex(32)
        self.handlers: set[asyncio.Task[None]] = set()
        self.last_request = monotonic()
        self.streams = 0
        self.listener: socket.socket
        self.accepting: asyncio.Task[None]

    @property
    def port(self) -> int:
        return int(self.listener.getsockname()[1])

    async def __aenter__(self) -> Self:
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setblocking(False)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen()
        try:
            self.engine.start_workers(self.concurrency)
        except BaseException:
            self.listener.close()
            raise
        self.accepting = asyncio.create_task(self._accept())
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.accepting.cancel()
        with suppress(asyncio.CancelledError):
            await self.accepting
        self.listener.close()
        tasks = tuple(self.handlers)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def wait_idle(self) -> None:
        if self.idle_timeout is None:
            await asyncio.Future[None]()
        assert self.idle_timeout is not None
        while True:
            deadline = max(self.engine.last_work, self.last_request) + self.idle_timeout
            if not self.handlers and not self.engine.busy and monotonic() >= deadline:
                return
            await asyncio.sleep(
                max(0.01, min(self.idle_timeout, deadline - monotonic()))
                if not self.handlers and not self.engine.busy
                else self.idle_timeout
            )

    async def _accept(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            conn, _ = await loop.sock_accept(self.listener)
            conn.setblocking(False)
            task = asyncio.create_task(self._handle(conn))
            self.handlers.add(task)
            task.add_done_callback(self.handlers.discard)

    async def _handle(self, conn: socket.socket) -> None:
        loop = asyncio.get_running_loop()
        authenticated = False
        try:
            try:
                async with asyncio.timeout(5):
                    raw = bytearray()
                    while b"\r\n\r\n" not in raw:
                        chunk = await loop.sock_recv(conn, 8192)
                        if not chunk:
                            return
                        raw.extend(chunk)
                        if len(raw) > 65536:
                            raise ValueError("request headers are too large")
                    prefix, _, rest = raw.partition(b"\r\n\r\n")
                    header = prefix.decode("latin-1")
                    first, *rows = header.rstrip("\r\n").split("\r\n")
                    method, target, version = first.split()
                    headers = {}
                    for row in rows:
                        key, value = row.split(":", 1)
                        key = key.lower()
                        if key in headers:
                            raise ValueError("duplicate header")
                        headers[key] = value.strip()
                    if version != "HTTP/1.1" or "transfer-encoding" in headers:
                        raise ValueError("unsupported request framing")
                    authorization = headers.get("authorization", "")
                    if not hmac.compare_digest(
                        authorization.encode(), ("Bearer " + self.token).encode()
                    ):
                        await self._reply(conn, 401, {"error": "authentication required"})
                        return
                    authenticated = True
                    length = int(headers.get("content-length", "0"))
                    if not 0 <= length <= 8 * 1024 * 1024:
                        raise ValueError("invalid request size")
                    while len(rest) < length:
                        chunk = await loop.sock_recv(conn, min(65536, length - len(rest)))
                        if not chunk:
                            return
                        rest.extend(chunk)
                    body = json.loads(rest[:length]) if length else {}
                    if not isinstance(body, dict):
                        raise ValueError("request requires an object")
                parsed = urlsplit(target)
                path = [unquote(p) for p in parsed.path.strip("/").split("/")]
                if (
                    method == "GET"
                    and len(path) == 6
                    and path[:2] == ["v1", "sessions"]
                    and path[3] == "resources"
                    and path[5] == "content"
                ):
                    await self._resource(conn, path[2], path[4])
                    return
                if method == "GET" and path == ["v1", "mcp", "stream"]:
                    async with aclosing(self._mcp_frames()) as frames:
                        await self._send_stream(conn, frames)
                    return
                if (
                    method == "GET"
                    and len(path) == 4
                    and path[:2] == ["v1", "sessions"]
                    and path[3] == "stream"
                ):
                    params = dict(parse_qsl(parsed.query))
                    await self._stream(
                        path[2],
                        conn,
                        view=params.get("view"),
                        reuse_history=params.get("reuse_history") == "true",
                    )
                    return
                result = await dispatch(
                    self.engine, method, path, body, dict(parse_qsl(parsed.query))
                )
                await self._reply(conn, 200, result)
            except MissingRecordError as exc:
                await self._reply(conn, 404, {"error": str(exc)})
            except TreeMembershipChanged as exc:
                await self._reply(conn, 409, {"error": str(exc), "code": "tree_changed"})
            except TimeoutError:
                await self._reply(conn, 408, {"error": "request timed out"})
            except ConfigError as exc:
                await self._reply(conn, 400, {"error": str(exc), "code": "configuration"})
            except SkillActivationError as exc:
                await self._reply(
                    conn, 400, {"error": str(exc), "code": exc.code, "skill_name": exc.skill_name}
                )
            except ConflictError as exc:
                await self._reply(conn, 409, {"error": str(exc)})
            except (OuroError, ValueError, KeyError, TypeError, asyncio.LimitOverrunError) as exc:
                await self._reply(conn, 400, {"error": str(exc)})
        except ConnectionError, asyncio.IncompleteReadError, TimeoutError:
            pass
        except Exception:
            logging.getLogger(__name__).exception("Local engine request failed")
            with suppress(ConnectionError):
                await self._reply(conn, 500, {"error": "internal engine error"})
        finally:
            if authenticated:
                self.last_request = monotonic()
            conn.close()

    @staticmethod
    async def _reply(conn: socket.socket, status: int, data: Any) -> None:
        payload = encode(data)
        await asyncio.get_running_loop().sock_sendall(
            conn,
            f"HTTP/1.1 {status} {HTTPStatus(status).phrase}\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode()
            + payload,
        )

    async def _resource(self, conn: socket.socket, sid: str, rid: str) -> None:
        resources = self.engine.sessions.resources

        def prepare(stack: ExitStack) -> tuple[int, BinaryIO]:
            refs = visible_resources(resources, sid, (rid,))
            if not refs:
                raise MissingRecordError(rid)
            try:
                return refs[0].size, stack.enter_context(resources.open(sid, rid))
            except FileNotFoundError as exc:
                raise MissingRecordError(f"Resource file missing for {rid}") from exc

        loop = asyncio.get_running_loop()
        with ExitStack() as stack:
            size, source = await run_blocking(prepare, stack)
            await loop.sock_sendall(
                conn,
                (
                    "HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\n"
                    f"Content-Length: {size}\r\nConnection: close\r\n\r\n"
                ).encode(),
            )
            try:
                while chunk := await run_blocking(source.read, 256 * 1024):
                    await loop.sock_sendall(conn, chunk)
            except OSError as exc:
                raise ConnectionError("Resource transfer interrupted") from exc

    async def _stream(
        self, sid: str, conn: socket.socket, *, view: str | None, reuse_history: bool
    ) -> None:
        async def frames() -> AsyncGenerator[bytes]:
            async for event in events:
                yield b"event: " + event["kind"].encode() + b"\ndata: " + encode(event) + b"\n\n"

        async with (
            aclosing(self.engine.observe(sid, view, reuse_history=reuse_history)) as events,
            aclosing(frames()) as packets,
        ):
            await self._send_stream(conn, packets)

    async def _mcp_frames(self) -> AsyncGenerator[bytes]:
        async with aclosing(self.engine.settings.mcp.status_changes()) as changes:
            async for records in changes:
                yield b"data: " + encode({"servers": records}) + b"\n\n"

    async def _send_stream(self, conn: socket.socket, packets: AsyncIterator[bytes]) -> None:
        loop = asyncio.get_running_loop()
        await loop.sock_sendall(
            conn,
            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
            b"Cache-Control: no-store\r\nConnection: close\r\n\r\n" + await anext(packets),
        )
        self.streams += 1
        disconnected = asyncio.create_task(loop.sock_recv(conn, 1))

        async def send() -> None:
            async for packet in packets:
                await loop.sock_sendall(conn, packet)

        sending = asyncio.create_task(send())
        try:
            done, _ = await asyncio.wait(
                (disconnected, sending), return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                task.result()
        finally:
            self.streams -= 1
            disconnected.cancel()
            sending.cancel()
            await asyncio.gather(disconnected, sending, return_exceptions=True)
