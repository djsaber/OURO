"""HTTP framing shared by endpoint discovery and engine requests."""

import asyncio
import socket
from collections.abc import AsyncIterator


async def send_request(
    conn: socket.socket, token: str, method: str, path: str, content: bytes = b""
) -> tuple[int, AsyncIterator[bytes]]:
    """Read one response on a connected loopback socket owned by the caller."""
    loop = asyncio.get_running_loop()
    headers = (
        f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
        f"Authorization: Bearer {token}\r\n"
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
    header, _, rest = head.partition(b"\r\n\r\n")
    protocol, _, status_line = header.partition(b" ")
    if protocol != b"HTTP/1.1":
        raise ValueError("Invalid engine response")
    status = int(status_line.partition(b" ")[0])

    async def chunks() -> AsyncIterator[bytes]:
        if rest:
            yield bytes(rest)
        while data := await loop.sock_recv(conn, 65536):
            yield data

    return status, chunks()
