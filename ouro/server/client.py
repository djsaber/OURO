"""Async local engine client with a snapshot-first event subscription."""

import asyncio
import json
import os
import socket
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from itertools import batched
from pathlib import Path
from typing import Any, Self
from urllib.parse import quote, urlencode

from ouro.kernel.errors import ConfigError, ConflictError, MissingRecordError, TreeMembershipChanged
from ouro.kernel.ports.extensions import SkillPackage

from .discovery import Endpoint, discover


class EngineClient:
    def __init__(
        self, endpoint: Endpoint, *, home: Path | None = None, idle_timeout: float | None = 30
    ) -> None:
        self.endpoint = endpoint
        self.home = home
        self.idle_timeout = idle_timeout
        self.sockets: set[socket.socket] = set()

    @classmethod
    async def connect(cls, home: Path | None = None, *, idle_timeout: float | None = 30) -> Self:
        directory = (home or Path(os.environ.get("OURO_HOME") or Path.home() / ".ouro")).resolve()
        return cls(
            await discover(directory, idle_timeout=idle_timeout),
            home=directory,
            idle_timeout=idle_timeout,
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        for conn in self.sockets:
            conn.close()
        self.sockets.clear()

    @asynccontextmanager
    async def _exchange(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> AsyncIterator[tuple[int, AsyncIterator[bytes]]]:
        loop = asyncio.get_running_loop()
        content = json.dumps(body, separators=(",", ":")).encode() if body else b""
        for attempt in range(2):
            endpoint = self.endpoint
            conn = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            conn.setblocking(False)
            self.sockets.add(conn)
            connected = False
            try:
                await loop.sock_connect(conn, ("127.0.0.1", endpoint.port))
                connected = True
                headers = (
                    f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                    f"Authorization: Bearer {endpoint.token}\r\n"
                    f"Content-Type: application/json\r\nContent-Length: {len(content)}\r\n"
                    "Connection: close\r\n\r\n"
                )
                await loop.sock_sendall(conn, headers.encode("ascii") + content)
                head = bytearray()
                while b"\r\n\r\n" not in head:
                    chunk = await loop.sock_recv(conn, 8192)
                    if not chunk or len(head) > 65536:
                        raise ConnectionError("Incomplete engine response headers")
                    head.extend(chunk)
                break
            except BaseException as exc:
                self.sockets.discard(conn)
                conn.close()
                if (
                    not isinstance(exc, OSError)
                    or attempt
                    or self.home is None
                    or (connected and method != "GET")
                ):
                    raise
                self.endpoint = await discover(self.home, idle_timeout=self.idle_timeout)
        try:
            header, _, rest = head.partition(b"\r\n\r\n")
            status = int(header.split(b" ", 2)[1])

            async def chunks() -> AsyncIterator[bytes]:
                if rest:
                    yield bytes(rest)
                while data := await loop.sock_recv(conn, 65536):
                    yield data

            yield status, chunks()
        finally:
            self.sockets.discard(conn)
            conn.close()

    @staticmethod
    async def _json(status: int, chunks: AsyncIterator[bytes]) -> Any:
        data = json.loads(b"".join([chunk async for chunk in chunks]))
        if status == 409:
            if data.get("code") == "tree_changed":
                raise TreeMembershipChanged(data["error"])
            raise ConflictError(data["error"])
        if status == 404:
            raise MissingRecordError(data["error"])
        if status == 400:
            if data.get("code") == "configuration":
                raise ConfigError(data["error"])
            raise ValueError(data["error"])
        if status != 200:
            raise ConnectionError(f"Engine returned HTTP {status}: {data.get('error')}")
        return data

    async def request(self, method: str, path: str, /, **body: Any) -> Any:
        async with self._exchange(method, path, body) as (status, chunks):
            return await self._json(status, chunks)

    async def publish_plugin(
        self,
        source: str,
        *,
        owner: str | None = None,
        ref: str | None = None,
        subdirectory: str | None = None,
        update: bool = False,
        preview: bool = False,
    ) -> dict[str, Any]:
        path = Path(source).expanduser()
        return await self.request(
            "POST",
            "/v1/plugins/publish",
            source=str(path.resolve()) if path.exists() else source,
            owner=owner,
            ref=ref,
            subdirectory=subdirectory,
            update=update,
            preview=preview,
        )

    async def declared_skills(self) -> tuple[SkillPackage, ...]:
        return tuple(
            SkillPackage(**item) for item in await self.request("GET", "/v1/skills/packages")
        )

    async def resource_names(
        self, session_id: str, resource_ids: tuple[str, ...]
    ) -> dict[str, str]:
        """Keep request targets bounded even for large selections."""
        path = f"/v1/sessions/{quote(session_id, safe='')}/resources"
        selected = dict.fromkeys(resource_ids)
        names: dict[str, str] = {}
        for batch in batched(selected, 100, strict=False):
            query = urlencode({"ids": ",".join(batch)})
            rows = await self.request("GET", f"{path}?{query}")
            # Older engines ignore the filter and return all visible resources.
            for row in rows:
                if (rid := row["resource_id"]) in selected:
                    names[rid] = row["name"]
            if len(names) == len(selected):
                break
        return names

    async def tree_members(self, session_id: str, *, from_catalog: bool = False) -> tuple[str, ...]:
        base = "/v1/sessions/" + quote(session_id, safe="")
        selection = await self.request(
            "GET", base + "/tree-members" + ("?from_catalog=true" if from_catalog else "")
        )
        return tuple(selection["members"])

    async def follow_input(
        self,
        session_id: str,
        input_id: str,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        base = "/v1/sessions/" + quote(session_id, safe="")
        run_id = None
        async with self.stream(session_id) as events:
            async for event in events:
                if event["kind"] == "input" and event["payload"] == {
                    "input_id": input_id,
                    "status": "cancelled",
                }:
                    raise ConflictError("submitted input was cancelled")
                if event["kind"] in {"snapshot", "state"}:
                    if run_id is None:
                        receipt = await self.request(
                            "GET", base + "/inputs/" + quote(input_id, safe="")
                        )
                        if receipt["status"] == "cancelled":
                            raise ConflictError("submitted input was cancelled")
                        run_id = receipt["run_id"]
                    boundary = event["kind"] == "snapshot" or event["payload"].get("status") in {
                        "idle",
                        "failed",
                        "suspended",
                    }
                    if run_id and boundary:
                        run_url = base + "/runs/" + quote(run_id, safe="")
                        run = await self.request("GET", run_url)
                        if run["status"] in {"completed", "terminated", "suspended"}:
                            return await self.request("GET", run_url + "/result")
                if on_event and run_id and event["run_id"] == run_id:
                    on_event(event)
        raise ConnectionError("Engine stream closed before the submitted input settled")

    @asynccontextmanager
    async def stream(
        self, session_id: str, *, view: str | None = None, reuse_history: bool = False
    ) -> AsyncIterator[AsyncIterator[dict[str, Any]]]:
        path = f"/v1/sessions/{quote(session_id, safe='')}/stream"
        params = {"view": view} if view else {}
        if reuse_history:
            params["reuse_history"] = "true"
        async with self.events(path, params=params) as events:
            yield events

    @asynccontextmanager
    async def events(
        self, path: str, *, params: dict[str, str] | None = None
    ) -> AsyncIterator[AsyncIterator[dict[str, Any]]]:
        if params:
            path += "?" + urlencode(params)
        async with self._exchange("GET", path) as (status, chunks):
            if status != 200:
                await self._json(status, chunks)

            async def events() -> AsyncIterator[dict[str, Any]]:
                pending = bytearray()
                async for chunk in chunks:
                    pending.extend(chunk)
                    while (end := pending.find(b"\n")) >= 0:
                        line = pending[:end]
                        del pending[: end + 1]
                        if line.startswith(b"data: "):
                            yield json.loads(line[6:])

            yield events()
