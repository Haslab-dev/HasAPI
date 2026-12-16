"""
Pure Python RFC 7252 CoAP (Constrained Application Protocol) codec and async UDP router.
Zero external dependencies — uses only Python standard library (`asyncio`, `struct`, `json`, `inspect`).
"""

from __future__ import annotations

import asyncio
import inspect
import json
import struct
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from .cbor import cbor_decode, cbor_encode

# CoAP Message Types
CON = 0
NON = 1
ACK = 2
RST = 3

# CoAP Method Codes (class 0)
EMPTY = 0
GET = 1
POST = 2
PUT = 3
DELETE = 4

# CoAP Response Codes
CODE_CREATED = (2 << 5) | 1       # 2.01 (0x41)
CODE_CHANGED = (2 << 5) | 4       # 2.04 (0x44)
CODE_CONTENT = (2 << 5) | 5       # 2.05 (0x45)
CODE_NOT_FOUND = (4 << 5) | 4     # 4.04 (0x84)
CODE_INTERNAL_ERROR = (5 << 5) | 0  # 5.00 (0xA0)

# CoAP Option Numbers
OPT_OBSERVE = 6
OPT_URI_PATH = 11
OPT_CONTENT_FORMAT = 12
OPT_URI_QUERY = 15

# Common Content-Format IDs
CONTENT_FORMAT_TEXT = 0
CONTENT_FORMAT_JSON = 50
CONTENT_FORMAT_CBOR = 60

_PAYLOAD_MARKER = 0xFF


class CoapProtocolError(ValueError):
    """Raised when an invalid CoAP datagram is encountered."""


def coap_code(cls: int, detail: int) -> int:
    """Construct a CoAP 8-bit code from class (0..7) and detail (0..31)."""
    return ((cls & 0x07) << 5) | (detail & 0x1F)


def format_coap_code(code: int) -> str:
    """Format a CoAP code byte as `'c.dd'` (e.g. `'2.05'`)."""
    return f"{(code >> 5) & 0x07}.{code & 0x1F:02d}"


def _encode_ext(val: int) -> Tuple[int, bytes]:
    if val < 13:
        return val, b""
    if val < 269:
        return 13, bytes((val - 13,))
    if val < 65805:
        return 14, struct.pack(">H", val - 269)
    raise CoapProtocolError(f"CoAP option delta/length out of range: {val}")


def _decode_ext(nibble: int, data: bytes, offset: int) -> Tuple[int, int]:
    if nibble < 13:
        return nibble, offset
    if nibble == 13:
        if offset + 1 > len(data):
            raise CoapProtocolError("Truncated CoAP extended option (1-byte)")
        return data[offset] + 13, offset + 1
    if nibble == 14:
        if offset + 2 > len(data):
            raise CoapProtocolError("Truncated CoAP extended option (2-byte)")
        return struct.unpack_from(">H", data, offset)[0] + 269, offset + 2
    raise CoapProtocolError("Invalid CoAP option nibble 15")


@dataclass(slots=True)
class CoapMessage:
    msg_type: int = CON
    code: int = GET
    message_id: int = 0
    token: bytes = b""
    options: List[Tuple[int, bytes]] = field(default_factory=list)
    payload: bytes = b""

    @property
    def uri_path(self) -> str:
        segments = [
            val.decode("utf-8", errors="replace")
            for num, val in self.options
            if num == OPT_URI_PATH
        ]
        return "/" + "/".join(segments) if segments else "/"

    @property
    def uri_query(self) -> Dict[str, str]:
        query: Dict[str, str] = {}
        for num, val in self.options:
            if num == OPT_URI_QUERY:
                text = val.decode("utf-8", errors="replace")
                if "=" in text:
                    k, v = text.split("=", 1)
                    query[k] = v
                else:
                    query[text] = ""
        return query

    @property
    def content_format(self) -> Optional[int]:
        for num, val in self.options:
            if num == OPT_CONTENT_FORMAT:
                return int.from_bytes(val, "big") if val else 0
        return None

    @property
    def observe(self) -> Optional[int]:
        for num, val in self.options:
            if num == OPT_OBSERVE:
                return int.from_bytes(val, "big") if val else 0
        return None


def encode_coap(msg: CoapMessage) -> bytes:
    """Encode a `CoapMessage` into RFC 7252 wire bytes."""
    tkl = len(msg.token)
    if tkl > 8:
        raise CoapProtocolError(f"CoAP token length > 8: {tkl}")

    first_byte = (1 << 6) | ((msg.msg_type & 0x03) << 4) | (tkl & 0x0F)
    buf = bytearray(struct.pack(">BBH", first_byte, msg.code & 0xFF, msg.message_id & 0xFFFF))
    buf.extend(msg.token)

    prev_num = 0
    for opt_num, opt_val in sorted(msg.options, key=lambda item: item[0]):
        delta = opt_num - prev_num
        prev_num = opt_num
        d_nib, d_ext = _encode_ext(delta)
        l_nib, l_ext = _encode_ext(len(opt_val))
        buf.append((d_nib << 4) | l_nib)
        buf.extend(d_ext)
        buf.extend(l_ext)
        buf.extend(opt_val)

    if msg.payload:
        buf.append(_PAYLOAD_MARKER)
        buf.extend(msg.payload)

    return bytes(buf)


def decode_coap(data: bytes) -> CoapMessage:
    """Decode RFC 7252 CoAP wire bytes into a `CoapMessage`."""
    if len(data) < 4:
        raise CoapProtocolError("CoAP datagram shorter than 4-byte header")

    first_byte, code, message_id = struct.unpack_from(">BBH", data, 0)
    version = (first_byte >> 6) & 0x03
    if version != 1:
        raise CoapProtocolError(f"Unsupported CoAP version: {version}")
    msg_type = (first_byte >> 4) & 0x03
    tkl = first_byte & 0x0F
    if tkl > 8:
        raise CoapProtocolError(f"Invalid CoAP token length: {tkl}")

    offset = 4
    if offset + tkl > len(data):
        raise CoapProtocolError("Truncated CoAP token")
    token = data[offset : offset + tkl]
    offset += tkl

    options: List[Tuple[int, bytes]] = []
    prev_num = 0
    payload = b""

    while offset < len(data):
        byte = data[offset]
        if byte == _PAYLOAD_MARKER:
            offset += 1
            if offset >= len(data):
                raise CoapProtocolError("CoAP payload marker with empty payload")
            payload = data[offset:]
            break

        offset += 1
        d_nib = (byte >> 4) & 0x0F
        l_nib = byte & 0x0F
        delta, offset = _decode_ext(d_nib, data, offset)
        length, offset = _decode_ext(l_nib, data, offset)

        opt_num = prev_num + delta
        prev_num = opt_num
        if offset + length > len(data):
            raise CoapProtocolError("Truncated CoAP option value")
        options.append((opt_num, data[offset : offset + length]))
        offset += length

    return CoapMessage(
        msg_type=msg_type,
        code=code,
        message_id=message_id,
        token=token,
        options=options,
        payload=payload,
    )


def build_coap_request(
    method: int,
    path: str,
    payload: Union[bytes, str, dict, list, None] = None,
    msg_type: int = CON,
    message_id: int = 1,
    token: bytes = b"\x01",
    query: Optional[Dict[str, str]] = None,
    content_format: Optional[int] = None,
    observe: Optional[int] = None,
) -> CoapMessage:
    """Convenience builder for CoAP request messages."""
    options: List[Tuple[int, bytes]] = []
    if observe is not None:
        obs_bytes = b"" if observe == 0 else observe.to_bytes((observe.bit_length() + 7) // 8, "big")
        options.append((OPT_OBSERVE, obs_bytes))

    for seg in path.strip("/").split("/"):
        if seg:
            options.append((OPT_URI_PATH, seg.encode("utf-8")))

    raw_payload = b""
    if isinstance(payload, bytes):
        raw_payload = payload
    elif isinstance(payload, str):
        raw_payload = payload.encode("utf-8")
        if content_format is None:
            content_format = CONTENT_FORMAT_TEXT
    elif isinstance(payload, (dict, list)):
        if content_format == CONTENT_FORMAT_CBOR:
            raw_payload = cbor_encode(payload)
        else:
            raw_payload = json.dumps(payload).encode("utf-8")
            if content_format is None:
                content_format = CONTENT_FORMAT_JSON

    if content_format is not None:
        cf_bytes = b"" if content_format == 0 else content_format.to_bytes(
            (content_format.bit_length() + 7) // 8, "big"
        )
        options.append((OPT_CONTENT_FORMAT, cf_bytes))

    if query:
        for k, v in query.items():
            options.append((OPT_URI_QUERY, f"{k}={v}".encode("utf-8")))

    return CoapMessage(
        msg_type=msg_type,
        code=method,
        message_id=message_id,
        token=token,
        options=options,
        payload=raw_payload,
    )


# ---------------------------------------------------------------------------
# CoAP Router & UDP Server
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class CoapRequest:
    message: CoapMessage
    path: str
    params: Dict[str, str]
    query: Dict[str, str]
    addr: Tuple[str, int]

    @property
    def code(self) -> int:
        return self.message.code

    @property
    def payload(self) -> bytes:
        return self.message.payload

    @property
    def token(self) -> bytes:
        return self.message.token

    @property
    def message_id(self) -> int:
        return self.message.message_id

    @property
    def options(self) -> List[Tuple[int, bytes]]:
        return self.message.options

    def param(self, name: str, default: Optional[str] = None) -> Optional[str]:
        return self.params.get(name, default)

    def json(self) -> Any:
        return json.loads(self.message.payload.decode("utf-8"))

    def cbor(self) -> Any:
        return cbor_decode(self.message.payload)


def _match_path(pattern_parts: List[str], path_parts: List[str]) -> Optional[Dict[str, str]]:
    if len(pattern_parts) != len(path_parts):
        return None
    params: Dict[str, str] = {}
    for pat, seg in zip(pattern_parts, path_parts):
        if pat.startswith(":"):
            params[pat[1:]] = seg
        elif pat != seg:
            return None
    return params


class _CoapProtocol(asyncio.DatagramProtocol):
    def __init__(self, router: "CoapRouter") -> None:
        self.router = router
        self.transport: Optional[asyncio.DatagramTransport] = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: Tuple[str, int]) -> None:
        asyncio.create_task(self.router._handle_datagram(data, addr, self.transport))


class CoapRouter:
    """
    Async CoAP UDP server with `:param` path routing (`get`, `post`, `put`, `delete`).
    Built on `asyncio.DatagramProtocol` with zero external dependencies.
    """

    def __init__(self) -> None:
        self._routes: List[Tuple[int, List[str], Callable]] = []
        self._transport: Optional[asyncio.DatagramTransport] = None
        self._port: int = 0

    @property
    def port(self) -> int:
        return self._port

    def add_route(self, method: int, path: str, handler: Callable) -> Callable:
        parts = [p for p in path.strip("/").split("/") if p]
        self._routes.append((method, parts, handler))
        return handler

    def get(self, path: str, handler: Optional[Callable] = None) -> Callable:
        return self._register(GET, path, handler)

    def post(self, path: str, handler: Optional[Callable] = None) -> Callable:
        return self._register(POST, path, handler)

    def put(self, path: str, handler: Optional[Callable] = None) -> Callable:
        return self._register(PUT, path, handler)

    def delete(self, path: str, handler: Optional[Callable] = None) -> Callable:
        return self._register(DELETE, path, handler)

    def _register(self, method: int, path: str, handler: Optional[Callable]) -> Callable:
        if handler is not None:
            return self.add_route(method, path, handler)

        def decorator(fn: Callable) -> Callable:
            return self.add_route(method, path, fn)

        return decorator

    async def start(self, host: str = "127.0.0.1", port: int = 5683) -> None:
        loop = asyncio.get_running_loop()
        transport, _ = await loop.create_datagram_endpoint(
            lambda: _CoapProtocol(self),
            local_addr=(host, port),
        )
        self._transport = transport  # type: ignore[assignment]
        sockname = transport.get_extra_info("sockname")
        if sockname:
            self._port = sockname[1]

    async def close(self) -> None:
        if self._transport is not None:
            self._transport.close()
            self._transport = None

    def _normalize_response(
        self,
        req_msg: CoapMessage,
        result: Any,
    ) -> CoapMessage:
        reply_type = ACK if req_msg.msg_type == CON else NON
        if isinstance(result, CoapMessage):
            return CoapMessage(
                msg_type=result.msg_type if result.msg_type != CON else reply_type,
                code=result.code,
                message_id=req_msg.message_id,
                token=req_msg.token,
                options=result.options,
                payload=result.payload,
            )

        default_code = (
            CODE_CONTENT
            if req_msg.code == GET
            else CODE_CREATED
            if req_msg.code == POST
            else CODE_CHANGED
        )
        options: List[Tuple[int, bytes]] = []
        resp_code = default_code
        body: Any = result

        if isinstance(result, tuple):
            if len(result) == 2:
                resp_code, body = result
            elif len(result) == 3:
                resp_code, body, cf = result
                cf_bytes = b"" if cf == 0 else cf.to_bytes((cf.bit_length() + 7) // 8, "big")
                options.append((OPT_CONTENT_FORMAT, cf_bytes))

        if body is None:
            raw_payload = b""
        elif isinstance(body, bytes):
            raw_payload = body
        elif isinstance(body, str):
            raw_payload = body.encode("utf-8")
            if not any(n == OPT_CONTENT_FORMAT for n, _ in options):
                options.append((OPT_CONTENT_FORMAT, b""))
        elif isinstance(body, (dict, list)):
            raw_payload = json.dumps(body).encode("utf-8")
            if not any(n == OPT_CONTENT_FORMAT for n, _ in options):
                options.append((OPT_CONTENT_FORMAT, bytes((CONTENT_FORMAT_JSON,))))
        else:
            raw_payload = str(body).encode("utf-8")

        return CoapMessage(
            msg_type=reply_type,
            code=resp_code,
            message_id=req_msg.message_id,
            token=req_msg.token,
            options=options,
            payload=raw_payload,
        )

    async def _handle_datagram(
        self,
        data: bytes,
        addr: Tuple[str, int],
        transport: Optional[asyncio.DatagramTransport],
    ) -> None:
        if transport is None:
            return
        try:
            msg = decode_coap(data)
        except CoapProtocolError:
            return

        if msg.msg_type in (ACK, RST):
            return

        path = msg.uri_path
        path_parts = [p for p in path.strip("/").split("/") if p]
        matched_handler: Optional[Callable] = None
        matched_params: Dict[str, str] = {}

        for route_method, pattern_parts, handler in self._routes:
            if route_method != msg.code:
                continue
            params = _match_path(pattern_parts, path_parts)
            if params is not None:
                matched_handler = handler
                matched_params = params
                break

        reply_type = ACK if msg.msg_type == CON else NON

        if matched_handler is None:
            resp = CoapMessage(
                msg_type=reply_type,
                code=CODE_NOT_FOUND,
                message_id=msg.message_id,
                token=msg.token,
                payload=b"Not Found",
            )
            transport.sendto(encode_coap(resp), addr)
            return

        req = CoapRequest(
            message=msg,
            path=path,
            params=matched_params,
            query=msg.uri_query,
            addr=addr,
        )

        try:
            sig = inspect.signature(matched_handler)
            res = matched_handler(req) if len(sig.parameters) >= 1 else matched_handler()
            if inspect.isawaitable(res):
                res = await res
            resp = self._normalize_response(msg, res)
        except Exception:
            resp = CoapMessage(
                msg_type=reply_type,
                code=CODE_INTERNAL_ERROR,
                message_id=msg.message_id,
                token=msg.token,
                payload=b"Internal Server Error",
            )

        transport.sendto(encode_coap(resp), addr)


__all__ = [
    "CON",
    "NON",
    "ACK",
    "RST",
    "EMPTY",
    "GET",
    "POST",
    "PUT",
    "DELETE",
    "CODE_CREATED",
    "CODE_CHANGED",
    "CODE_CONTENT",
    "CODE_NOT_FOUND",
    "CODE_INTERNAL_ERROR",
    "OPT_OBSERVE",
    "OPT_URI_PATH",
    "OPT_CONTENT_FORMAT",
    "OPT_URI_QUERY",
    "CONTENT_FORMAT_TEXT",
    "CONTENT_FORMAT_JSON",
    "CONTENT_FORMAT_CBOR",
    "CoapProtocolError",
    "CoapMessage",
    "CoapRequest",
    "CoapRouter",
    "coap_code",
    "format_coap_code",
    "encode_coap",
    "decode_coap",
    "decode_coap_packet",
    "build_coap_request",
]

decode_coap_packet = decode_coap
