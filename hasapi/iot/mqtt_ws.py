"""
Pure Python RFC 6455 WebSocket Handshake & Binary Frame Codec for MQTT-over-WebSockets.
Zero external dependencies — uses only Python standard library.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import ssl
import struct
from typing import TYPE_CHECKING, Dict, Optional, Tuple

if TYPE_CHECKING:
    from .mqtt import MqttBroker

WS_MAGIC = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

OP_CONTINUATION = 0x0
OP_TEXT = 0x1
OP_BINARY = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA


class WebSocketProtocolError(ValueError):
    """Raised when an invalid RFC 6455 frame or handshake is encountered."""


def compute_accept_key(sec_websocket_key: str) -> str:
    """Compute the RFC 6455 `Sec-WebSocket-Accept` header value."""
    digest = hashlib.sha1(sec_websocket_key.strip().encode("ascii") + WS_MAGIC).digest()
    return base64.b64encode(digest).decode("ascii")


def _apply_mask(data: bytes, mask_key: bytes) -> bytes:
    if not data:
        return b""
    out = bytearray(len(data))
    for i, b in enumerate(data):
        out[i] = b ^ mask_key[i & 3]
    return bytes(out)


def encode_ws_frame(
    payload: bytes,
    opcode: int = OP_BINARY,
    *,
    fin: bool = True,
    mask: bool = False,
    mask_key: Optional[bytes] = None,
) -> bytes:
    """Encode a payload into an RFC 6455 WebSocket frame."""
    first_byte = (0x80 if fin else 0x00) | (opcode & 0x0F)
    length = len(payload)
    mask_bit = 0x80 if mask else 0x00

    header = bytearray([first_byte])
    if length < 126:
        header.append(mask_bit | length)
    elif length < 0x10000:
        header.append(mask_bit | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(mask_bit | 127)
        header.extend(struct.pack("!Q", length))

    if mask:
        key = mask_key if mask_key is not None else os.urandom(4)
        if len(key) != 4:
            raise ValueError("WebSocket mask_key must be 4 bytes")
        header.extend(key)
        return bytes(header) + _apply_mask(payload, key)

    return bytes(header) + payload


async def read_ws_frame(
    reader: asyncio.StreamReader,
    max_size: int = 16 * 1024 * 1024,
) -> Tuple[int, bytes, bool]:
    """Read and decode a single RFC 6455 WebSocket frame from `reader`."""
    hdr = await reader.readexactly(2)
    b1, b2 = hdr[0], hdr[1]
    fin = bool(b1 & 0x80)
    opcode = b1 & 0x0F
    if opcode in (0x3, 0x4, 0x5, 0x6, 0x7, 0xB, 0xC, 0xD, 0xE, 0xF):
        raise ValueError(f"Reserved WebSocket opcode: 0x{opcode:x}")
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F

    if length == 126:
        length = struct.unpack("!H", await reader.readexactly(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", await reader.readexactly(8))[0]

    if length > max_size:
        raise ValueError(f"WebSocket frame length {length} exceeds max_size {max_size}")

    mask_key = await reader.readexactly(4) if masked else None
    payload = await reader.readexactly(length) if length > 0 else b""
    if mask_key is not None:
        payload = _apply_mask(payload, mask_key)

    return opcode, payload, fin


class _WsMqttWriter:
    """StreamWriter-compatible adapter that wraps MQTT bytes in WS binary frames."""

    def __init__(self, raw_writer: asyncio.StreamWriter) -> None:
        self._writer = raw_writer
        self._closed = False

    def write(self, data: bytes) -> None:
        if self._closed or not data:
            return
        self._writer.write(encode_ws_frame(data, opcode=OP_BINARY, fin=True, mask=False))

    async def drain(self) -> None:
        if not self._closed:
            await self._writer.drain()

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                self._writer.write(encode_ws_frame(b"", opcode=OP_CLOSE, fin=True, mask=False))
            except Exception:
                pass
            self._writer.close()

    async def wait_closed(self) -> None:
        try:
            await self._writer.wait_closed()
        except Exception:
            pass


class _WsMqttReader:
    """StreamReader-compatible adapter that unwraps WS binary frames into an MQTT byte stream."""

    def __init__(
        self,
        raw_reader: asyncio.StreamReader,
        raw_writer: asyncio.StreamWriter,
    ) -> None:
        self._reader = raw_reader
        self._writer = raw_writer
        self._buffer = bytearray()

    async def readexactly(self, n: int) -> bytes:
        while len(self._buffer) < n:
            opcode, payload, _fin = await read_ws_frame(self._reader)
            if opcode in (OP_BINARY, OP_TEXT, OP_CONTINUATION):
                self._buffer.extend(payload)
            elif opcode == OP_PING:
                self._writer.write(encode_ws_frame(payload, opcode=OP_PONG, fin=True, mask=False))
                await self._writer.drain()
            elif opcode == OP_PONG:
                continue
            elif opcode == OP_CLOSE:
                raise asyncio.IncompleteReadError(bytes(self._buffer), n)
            else:
                raise WebSocketProtocolError(f"Unsupported WebSocket opcode: {opcode}")

        out = bytes(self._buffer[:n])
        del self._buffer[:n]
        return out


async def _read_http_upgrade_headers(reader: asyncio.StreamReader) -> Tuple[str, Dict[str, str]]:
    """Read HTTP/1.1 upgrade request line and headers."""
    raw = await reader.readuntil(b"\r\n\r\n")
    text = raw.decode("latin-1")
    lines = text.split("\r\n")
    request_line = lines[0]
    headers: Dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return request_line, headers


async def handle_mqtt_ws_connection(
    broker: "MqttBroker",
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
) -> None:
    """
    Perform RFC 6455 HTTP Upgrade handshake and pipe two-way MQTT binary frames
    into `broker._on_client`.
    """
    try:
        _req_line, headers = await _read_http_upgrade_headers(reader)
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError, OSError):
        writer.close()
        return

    ws_key = headers.get("sec-websocket-key")
    if not ws_key:
        writer.write(
            b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        )
        await writer.drain()
        writer.close()
        return

    accept_key = compute_accept_key(ws_key)
    resp_lines = [
        "HTTP/1.1 101 Switching Protocols",
        "Upgrade: websocket",
        "Connection: Upgrade",
        f"Sec-WebSocket-Accept: {accept_key}",
    ]

    proto_hdr = headers.get("sec-websocket-protocol", "")
    if proto_hdr:
        offered = [p.strip() for p in proto_hdr.split(",") if p.strip()]
        chosen = "mqtt" if "mqtt" in offered else offered[0]
        resp_lines.append(f"Sec-WebSocket-Protocol: {chosen}")

    resp_bytes = ("\r\n".join(resp_lines) + "\r\n\r\n").encode("latin-1")
    writer.write(resp_bytes)
    await writer.drain()

    ws_reader = _WsMqttReader(reader, writer)
    ws_writer = _WsMqttWriter(writer)
    await broker._on_client(ws_reader, ws_writer)  # type: ignore[arg-type]


async def ws_server(
    broker: "MqttBroker",
    host: str = "127.0.0.1",
    port: int = 8083,
    ssl_context: Optional[ssl.SSLContext] = None,
) -> asyncio.AbstractServer:
    """Start a standalone asyncio WebSocket server backed by `broker`."""
    return await asyncio.start_server(
        broker.ws_handler(),
        host,
        port,
        ssl=ssl_context,
    )


__all__ = [
    "WS_MAGIC",
    "OP_CONTINUATION",
    "OP_TEXT",
    "OP_BINARY",
    "OP_CLOSE",
    "OP_PING",
    "OP_PONG",
    "WebSocketProtocolError",
    "compute_accept_key",
    "encode_ws_frame",
    "read_ws_frame",
    "handle_mqtt_ws_connection",
    "ws_server",
]
