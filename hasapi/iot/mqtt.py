"""
Pure Python MQTT v3.1.1 wire packet codec and async TCP broker (`MqttBroker`).
Zero external dependencies — uses only Python standard library (`asyncio`, `struct`, `json`, `inspect`).
"""

from __future__ import annotations

import asyncio
import inspect
import json
import ssl
import struct
from dataclasses import dataclass
from typing import (
    Any,
    AsyncIterator,
    Callable,
    Dict,
    List,
    Optional,
    Set,
    Tuple,
    Union,
)

# MQTT v3.1.1 Control Packet Types
CONNECT = 1
CONNACK = 2
PUBLISH = 3
PUBACK = 4
SUBSCRIBE = 8
SUBACK = 9
UNSUBSCRIBE = 10
UNSUBACK = 11
PINGREQ = 12
PINGRESP = 13
DISCONNECT = 14

# CONNACK Return Codes
CONNACK_ACCEPTED = 0x00
CONNACK_UNACCEPTABLE_PROTOCOL = 0x01
CONNACK_IDENTIFIER_REJECTED = 0x02
CONNACK_SERVER_UNAVAILABLE = 0x03
CONNACK_BAD_CREDENTIALS = 0x04
CONNACK_NOT_AUTHORIZED = 0x05


class MqttProtocolError(ValueError):
    """Raised when an invalid MQTT packet is encountered."""


def match_topic(filter_str: str, topic: str) -> bool:
    """
    Match an MQTT topic against a subscription filter supporting `+` and `#` wildcards
    according to MQTT v3.1.1 Section 4.7.
    """
    if not filter_str or not topic:
        return False
    # MQTT 3.1.1 Section 4.7.2: $-prefixed topics do not match leading + or # wildcards
    if topic.startswith("$") and (filter_str.startswith("+") or filter_str.startswith("#")):
        return False

    f_parts = filter_str.split("/")
    t_parts = topic.split("/")

    for i, fp in enumerate(f_parts):
        if fp == "#":
            return i == len(f_parts) - 1
        if "#" in fp:
            return False
        if i >= len(t_parts):
            return False
        if fp == "+":
            continue
        if "+" in fp:
            return False
        if fp != t_parts[i]:
            return False

    return len(f_parts) == len(t_parts)


# ---------------------------------------------------------------------------
# Wire Codec Helpers
# ---------------------------------------------------------------------------


def _encode_varint(value: int) -> bytes:
    if value < 0 or value > 268_435_455:
        raise MqttProtocolError(f"Remaining length out of range: {value}")
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value > 0:
            byte |= 0x80
        out.append(byte)
        if value == 0:
            break
    return bytes(out)


def _decode_varint(buf: bytes, offset: int) -> Tuple[int, int]:
    multiplier = 1
    value = 0
    for _ in range(4):
        if offset >= len(buf):
            raise MqttProtocolError("Truncated MQTT remaining length")
        byte = buf[offset]
        offset += 1
        value += (byte & 0x7F) * multiplier
        if (byte & 0x80) == 0:
            return value, offset
        multiplier *= 128
    raise MqttProtocolError("Malformed MQTT remaining length")


async def _read_varint(reader: asyncio.StreamReader) -> int:
    multiplier = 1
    value = 0
    for _ in range(4):
        raw = await reader.readexactly(1)
        byte = raw[0]
        value += (byte & 0x7F) * multiplier
        if (byte & 0x80) == 0:
            return value
        multiplier *= 128
    raise MqttProtocolError("Malformed MQTT remaining length")


def _encode_str(text: str) -> bytes:
    raw = text.encode("utf-8")
    return struct.pack(">H", len(raw)) + raw


def _encode_bytes(data: bytes) -> bytes:
    return struct.pack(">H", len(data)) + data


def _decode_str(buf: bytes, offset: int) -> Tuple[str, int]:
    if offset + 2 > len(buf):
        raise MqttProtocolError("Truncated MQTT string length")
    (length,) = struct.unpack_from(">H", buf, offset)
    offset += 2
    end = offset + length
    if end > len(buf):
        raise MqttProtocolError("Truncated MQTT string payload")
    return buf[offset:end].decode("utf-8"), end


def _decode_bytes(buf: bytes, offset: int) -> Tuple[bytes, int]:
    if offset + 2 > len(buf):
        raise MqttProtocolError("Truncated MQTT binary length")
    (length,) = struct.unpack_from(">H", buf, offset)
    offset += 2
    end = offset + length
    if end > len(buf):
        raise MqttProtocolError("Truncated MQTT binary payload")
    return buf[offset:end], end


def _wrap_packet(packet_type: int, flags: int, body: bytes) -> bytes:
    header = ((packet_type & 0x0F) << 4) | (flags & 0x0F)
    return bytes((header,)) + _encode_varint(len(body)) + body


# ---------------------------------------------------------------------------
# Packet Dataclasses
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class MqttConnect:
    client_id: str
    clean_session: bool = True
    keep_alive: int = 60
    username: Optional[str] = None
    password: Optional[bytes] = None
    will_topic: Optional[str] = None
    will_message: Optional[bytes] = None
    will_qos: int = 0
    will_retain: bool = False
    protocol_level: int = 4


@dataclass(slots=True)
class MqttConnack:
    return_code: int = CONNACK_ACCEPTED
    session_present: bool = False


@dataclass(slots=True)
class MqttPublish:
    topic: str
    payload: bytes
    qos: int = 0
    retain: bool = False
    dup: bool = False
    packet_id: Optional[int] = None


@dataclass(slots=True)
class MqttPuback:
    packet_id: int


@dataclass(slots=True)
class MqttSubscribe:
    packet_id: int
    topics: List[Tuple[str, int]]


@dataclass(slots=True)
class MqttSuback:
    packet_id: int
    return_codes: List[int]


@dataclass(slots=True)
class MqttUnsubscribe:
    packet_id: int
    topics: List[str]


@dataclass(slots=True)
class MqttUnsuback:
    packet_id: int


@dataclass(slots=True)
class MqttPingreq:
    pass


@dataclass(slots=True)
class MqttPingresp:
    pass


@dataclass(slots=True)
class MqttDisconnect:
    pass


MqttPacket = Union[
    MqttConnect,
    MqttConnack,
    MqttPublish,
    MqttPuback,
    MqttSubscribe,
    MqttSuback,
    MqttUnsubscribe,
    MqttUnsuback,
    MqttPingreq,
    MqttPingresp,
    MqttDisconnect,
]


# ---------------------------------------------------------------------------
# Packet Encoders
# ---------------------------------------------------------------------------


def encode_connect(
    client_id: str,
    clean_session: bool = True,
    keep_alive: int = 60,
    username: Optional[str] = None,
    password: Optional[Union[str, bytes]] = None,
    will_topic: Optional[str] = None,
    will_message: Optional[Union[str, bytes]] = None,
    will_qos: int = 0,
    will_retain: bool = False,
) -> bytes:
    flags = 0
    if clean_session:
        flags |= 0x02
    if will_topic is not None:
        flags |= 0x04
        flags |= (will_qos & 0x03) << 3
        if will_retain:
            flags |= 0x20
    if username is not None:
        flags |= 0x80
    if password is not None:
        flags |= 0x40

    body = bytearray()
    body.extend(_encode_str("MQTT"))
    body.append(4)  # Protocol level 4 (MQTT 3.1.1)
    body.append(flags)
    body.extend(struct.pack(">H", keep_alive))
    body.extend(_encode_str(client_id))

    if will_topic is not None:
        body.extend(_encode_str(will_topic))
        msg_bytes = (
            will_message.encode("utf-8")
            if isinstance(will_message, str)
            else (will_message or b"")
        )
        body.extend(_encode_bytes(msg_bytes))

    if username is not None:
        body.extend(_encode_str(username))
    if password is not None:
        pw_bytes = password.encode("utf-8") if isinstance(password, str) else password
        body.extend(_encode_bytes(pw_bytes))

    return _wrap_packet(CONNECT, 0, bytes(body))


def encode_connack(return_code: int = CONNACK_ACCEPTED, session_present: bool = False) -> bytes:
    ack_flags = 0x01 if session_present else 0x00
    return _wrap_packet(CONNACK, 0, bytes((ack_flags, return_code & 0xFF)))


def encode_publish(
    topic: str,
    payload: Union[bytes, str],
    qos: int = 0,
    retain: bool = False,
    dup: bool = False,
    packet_id: Optional[int] = None,
) -> bytes:
    if qos not in (0, 1):
        raise MqttProtocolError(f"Unsupported QoS level: {qos}")
    if qos > 0 and packet_id is None:
        raise MqttProtocolError("packet_id is required for QoS > 0")

    flags = ((1 if dup else 0) << 3) | ((qos & 0x03) << 1) | (1 if retain else 0)
    body = bytearray(_encode_str(topic))
    if qos > 0:
        body.extend(struct.pack(">H", packet_id))
    payload_bytes = payload.encode("utf-8") if isinstance(payload, str) else payload
    body.extend(payload_bytes)
    return _wrap_packet(PUBLISH, flags, bytes(body))


def encode_puback(packet_id: int) -> bytes:
    return _wrap_packet(PUBACK, 0, struct.pack(">H", packet_id))


def encode_subscribe(
    packet_id: int,
    topics: List[Union[str, Tuple[str, int]]],
) -> bytes:
    body = bytearray(struct.pack(">H", packet_id))
    for item in topics:
        if isinstance(item, tuple):
            topic_filter, qos = item
        else:
            topic_filter, qos = item, 0
        body.extend(_encode_str(topic_filter))
        body.append(qos & 0x03)
    return _wrap_packet(SUBSCRIBE, 0x02, bytes(body))


def encode_suback(packet_id: int, return_codes: List[int]) -> bytes:
    body = bytearray(struct.pack(">H", packet_id))
    body.extend(bytes(rc & 0xFF for rc in return_codes))
    return _wrap_packet(SUBACK, 0, bytes(body))


def encode_unsubscribe(packet_id: int, topics: List[str]) -> bytes:
    body = bytearray(struct.pack(">H", packet_id))
    for topic_filter in topics:
        body.extend(_encode_str(topic_filter))
    return _wrap_packet(UNSUBSCRIBE, 0x02, bytes(body))


def encode_unsuback(packet_id: int) -> bytes:
    return _wrap_packet(UNSUBACK, 0, struct.pack(">H", packet_id))


def encode_pingreq() -> bytes:
    return _wrap_packet(PINGREQ, 0, b"")


def encode_pingresp() -> bytes:
    return _wrap_packet(PINGRESP, 0, b"")


def encode_disconnect() -> bytes:
    return _wrap_packet(DISCONNECT, 0, b"")


# ---------------------------------------------------------------------------
# Packet Decoders
# ---------------------------------------------------------------------------


def decode_packet_body(packet_type: int, flags: int, body: bytes) -> MqttPacket:
    if packet_type == CONNECT:
        proto_name, off = _decode_str(body, 0)
        if proto_name not in ("MQTT", "MQIsdp"):
            raise MqttProtocolError(f"Unsupported protocol name: {proto_name}")
        if off + 4 > len(body):
            raise MqttProtocolError("Truncated CONNECT header")
        proto_level = body[off]
        connect_flags = body[off + 1]
        (keep_alive,) = struct.unpack_from(">H", body, off + 2)
        off += 4

        clean_session = bool(connect_flags & 0x02)
        will_flag = bool(connect_flags & 0x04)
        will_qos = (connect_flags >> 3) & 0x03
        will_retain = bool(connect_flags & 0x20)
        password_flag = bool(connect_flags & 0x40)
        username_flag = bool(connect_flags & 0x80)

        client_id, off = _decode_str(body, off)
        will_topic = None
        will_message = None
        if will_flag:
            will_topic, off = _decode_str(body, off)
            will_message, off = _decode_bytes(body, off)

        username = None
        if username_flag:
            username, off = _decode_str(body, off)

        password = None
        if password_flag:
            password, off = _decode_bytes(body, off)

        return MqttConnect(
            client_id=client_id,
            clean_session=clean_session,
            keep_alive=keep_alive,
            username=username,
            password=password,
            will_topic=will_topic,
            will_message=will_message,
            will_qos=will_qos,
            will_retain=will_retain,
            protocol_level=proto_level,
        )

    if packet_type == CONNACK:
        if len(body) != 2:
            raise MqttProtocolError("Invalid CONNACK length")
        return MqttConnack(
            session_present=bool(body[0] & 0x01),
            return_code=body[1],
        )

    if packet_type == PUBLISH:
        dup = bool(flags & 0x08)
        qos = (flags >> 1) & 0x03
        retain = bool(flags & 0x01)
        topic, off = _decode_str(body, 0)
        packet_id = None
        if qos > 0:
            if off + 2 > len(body):
                raise MqttProtocolError("Missing packet_id in QoS > 0 PUBLISH")
            (packet_id,) = struct.unpack_from(">H", body, off)
            off += 2
        payload = body[off:]
        return MqttPublish(
            topic=topic,
            payload=payload,
            qos=qos,
            retain=retain,
            dup=dup,
            packet_id=packet_id,
        )

    if packet_type == PUBACK:
        if len(body) != 2:
            raise MqttProtocolError("Invalid PUBACK length")
        (packet_id,) = struct.unpack_from(">H", body, 0)
        return MqttPuback(packet_id=packet_id)

    if packet_type == SUBSCRIBE:
        if len(body) < 2:
            raise MqttProtocolError("Truncated SUBSCRIBE packet")
        (packet_id,) = struct.unpack_from(">H", body, 0)
        off = 2
        topics: List[Tuple[str, int]] = []
        while off < len(body):
            topic_filter, off = _decode_str(body, off)
            if off >= len(body):
                raise MqttProtocolError("Missing QoS byte in SUBSCRIBE")
            qos = body[off] & 0x03
            off += 1
            topics.append((topic_filter, qos))
        return MqttSubscribe(packet_id=packet_id, topics=topics)

    if packet_type == SUBACK:
        if len(body) < 2:
            raise MqttProtocolError("Truncated SUBACK packet")
        (packet_id,) = struct.unpack_from(">H", body, 0)
        return MqttSuback(packet_id=packet_id, return_codes=list(body[2:]))

    if packet_type == UNSUBSCRIBE:
        if len(body) < 2:
            raise MqttProtocolError("Truncated UNSUBSCRIBE packet")
        (packet_id,) = struct.unpack_from(">H", body, 0)
        off = 2
        topics_list: List[str] = []
        while off < len(body):
            topic_filter, off = _decode_str(body, off)
            topics_list.append(topic_filter)
        return MqttUnsubscribe(packet_id=packet_id, topics=topics_list)

    if packet_type == UNSUBACK:
        if len(body) != 2:
            raise MqttProtocolError("Invalid UNSUBACK length")
        (packet_id,) = struct.unpack_from(">H", body, 0)
        return MqttUnsuback(packet_id=packet_id)

    if packet_type == PINGREQ:
        return MqttPingreq()

    if packet_type == PINGRESP:
        return MqttPingresp()

    if packet_type == DISCONNECT:
        return MqttDisconnect()

    raise MqttProtocolError(f"Unsupported MQTT packet type: {packet_type}")


def decode_packet(data: bytes) -> Tuple[MqttPacket, int]:
    """Decode a single MQTT packet from raw bytes, returning `(packet, bytes_consumed)`."""
    if len(data) < 2:
        raise MqttProtocolError("Truncated MQTT packet")
    header = data[0]
    packet_type = (header >> 4) & 0x0F
    flags = header & 0x0F
    remaining_len, off = _decode_varint(data, 1)
    end = off + remaining_len
    if end > len(data):
        raise MqttProtocolError("Truncated MQTT packet body")
    pkt = decode_packet_body(packet_type, flags, data[off:end])
    return pkt, end


async def read_packet(reader: asyncio.StreamReader) -> MqttPacket:
    """Read and decode a single MQTT v3.1.1 packet from an `asyncio.StreamReader`."""
    first = await reader.readexactly(1)
    header = first[0]
    packet_type = (header >> 4) & 0x0F
    flags = header & 0x0F
    remaining_len = await _read_varint(reader)
    body = await reader.readexactly(remaining_len) if remaining_len > 0 else b""
    return decode_packet_body(packet_type, flags, body)


# ---------------------------------------------------------------------------
# Async MQTT v3.1.1 Broker
# ---------------------------------------------------------------------------


class _NoopAwaitable:
    """Awaitable no-op returned when `publish()` is called without a running loop."""

    def __await__(self):
        if False:
            yield None
        return None


class _ClientSession:
    __slots__ = (
        "client_id",
        "reader",
        "writer",
        "subscriptions",
        "will_topic",
        "will_message",
        "will_qos",
        "will_retain",
        "clean_disconnect",
        "next_packet_id",
    )

    def __init__(self, client_id: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.client_id = client_id
        self.reader = reader
        self.writer = writer
        self.subscriptions: Dict[str, int] = {}
        self.will_topic: Optional[str] = None
        self.will_message: Optional[bytes] = None
        self.will_qos: int = 0
        self.will_retain: bool = False
        self.clean_disconnect: bool = False
        self.next_packet_id: int = 1

    def alloc_packet_id(self) -> int:
        pid = self.next_packet_id
        self.next_packet_id = 1 if pid >= 0xFFFF else pid + 1
        return pid


def _normalize_payload(payload: Any) -> bytes:
    if isinstance(payload, bytes):
        return payload
    if isinstance(payload, bytearray):
        return bytes(payload)
    if isinstance(payload, str):
        return payload.encode("utf-8")
    return json.dumps(payload).encode("utf-8")


class MqttBroker:
    """
    Lightweight, embedded MQTT v3.1.1 TCP broker built on `asyncio.start_server`.
    Supports QoS 0/1, RETAIN, LWT, authentication hooks, server-side `handle()` routes,
    in-process `publish()`, and `subscribe()` / `sse_bridge()` async generators.
    """

    def __init__(self) -> None:
        self._server: Optional[asyncio.AbstractServer] = None
        self._ws_server: Optional[asyncio.AbstractServer] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._port: int = 0
        self._ws_port: int = 0
        self._sessions: Set[_ClientSession] = set()
        self._client_tasks: Set[asyncio.Task] = set()
        self._retained: Dict[str, bytes] = {}
        self._handlers: List[Tuple[str, Callable]] = []
        self._auth_fn: Optional[Callable] = None
        self._inproc_subs: Set[Tuple[str, asyncio.Queue]] = set()

    @property
    def port(self) -> int:
        return self._port

    @property
    def ws_port(self) -> int:
        return self._ws_port

    def on_auth(self, fn: Callable) -> Callable:
        """Register an authentication callback `fn(client_id, username, password) -> bool`."""
        self._auth_fn = fn
        return fn

    def handle(self, topic_filter: str, handler: Optional[Callable] = None) -> Callable:
        """
        Register a server-side handler for `topic_filter`.
        Can be used as `@broker.handle("sensors/+/temp")` or `broker.handle("...", fn)`.
        """
        if handler is not None:
            self._handlers.append((topic_filter, handler))
            return handler

        def decorator(fn: Callable) -> Callable:
            self._handlers.append((topic_filter, fn))
            return fn

        return decorator

    async def start(
        self,
        host: str = "127.0.0.1",
        port: int = 1883,
        ssl_context: Optional[ssl.SSLContext] = None,
    ) -> None:
        """Start the MQTT TCP (or TLS/mTLS) server."""
        self._loop = asyncio.get_running_loop()
        self._server = await asyncio.start_server(
            self._on_client,
            host,
            port,
            ssl=ssl_context,
        )
        sockets = self._server.sockets
        if sockets:
            self._port = sockets[0].getsockname()[1]

    def ws_handler(self) -> Callable[[asyncio.StreamReader, asyncio.StreamWriter], Any]:
        """Return an asyncio stream handler for MQTT-over-WebSockets (RFC 6455)."""
        from .mqtt_ws import handle_mqtt_ws_connection

        async def _handler(
            reader: asyncio.StreamReader,
            writer: asyncio.StreamWriter,
        ) -> None:
            await handle_mqtt_ws_connection(self, reader, writer)

        return _handler

    async def start_ws(
        self,
        host: str = "127.0.0.1",
        port: int = 8083,
        ssl_context: Optional[ssl.SSLContext] = None,
    ) -> None:
        """Start an embedded MQTT-over-WebSockets server."""
        self._loop = asyncio.get_running_loop()
        self._ws_server = await asyncio.start_server(
            self.ws_handler(),
            host,
            port,
            ssl=ssl_context,
        )
        sockets = self._ws_server.sockets
        if sockets:
            self._ws_port = sockets[0].getsockname()[1]

    async def close(self) -> None:
        """Close all client connections and shut down the broker."""
        for session in list(self._sessions):
            session.clean_disconnect = True
            try:
                session.writer.close()
            except Exception:
                pass

        for task in list(self._client_tasks):
            task.cancel()
        if self._client_tasks:
            await asyncio.gather(*self._client_tasks, return_exceptions=True)

        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

        if self._ws_server is not None:
            self._ws_server.close()
            await self._ws_server.wait_closed()
            self._ws_server = None

        self._sessions.clear()
        self._client_tasks.clear()

    def publish(self, topic: str, payload: Any, retain: bool = False) -> Any:
        """
        Publish a message to `topic` from in-process code (sync-safe and awaitable).
        Returns an `asyncio.Task` when called on a running event loop, or a no-op awaitable.
        """
        raw = _normalize_payload(payload)
        self._update_retained(topic, raw, retain)
        self._push_inproc(topic, raw)

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if running_loop is not None:
            return running_loop.create_task(self._dispatch_remote_and_handlers(topic, raw))

        if self._loop is not None and self._loop.is_running():
            self._loop.call_soon_threadsafe(
                lambda: self._loop.create_task(self._dispatch_remote_and_handlers(topic, raw))
            )
        return _NoopAwaitable()

    async def subscribe(self, topic_filter: str) -> AsyncIterator[Tuple[str, bytes]]:
        """Async generator yielding `(topic, payload)` tuples matching `topic_filter`."""
        queue: asyncio.Queue[Tuple[str, bytes]] = asyncio.Queue()
        entry = (topic_filter, queue)
        self._inproc_subs.add(entry)
        try:
            for r_topic, r_payload in list(self._retained.items()):
                if match_topic(topic_filter, r_topic):
                    yield (r_topic, r_payload)
            while True:
                item = await queue.get()
                yield item
        finally:
            self._inproc_subs.discard(entry)

    async def sse_bridge(self, topic_filter: str) -> AsyncIterator[str]:
        """Async generator yielding SSE-formatted frames for `FastSSEResponse`."""
        async for topic, payload in self.subscribe(topic_filter):
            try:
                decoded = payload.decode("utf-8")
            except UnicodeDecodeError:
                decoded = payload.hex()
            frame = json.dumps({"topic": topic, "payload": decoded})
            yield f"event: mqtt\ndata: {frame}\n\n"

    # ------------------------------------------------------------------
    # Internal Dispatch & Connection Handling
    # ------------------------------------------------------------------

    def _update_retained(self, topic: str, payload: bytes, retain: bool) -> None:
        if not retain:
            return
        if payload == b"":
            self._retained.pop(topic, None)
        else:
            self._retained[topic] = payload

    def _push_inproc(self, topic: str, payload: bytes) -> None:
        for topic_filter, queue in list(self._inproc_subs):
            if match_topic(topic_filter, topic):
                queue.put_nowait((topic, payload))

    async def _invoke_handler(self, handler: Callable, topic: str, payload: bytes, client_id: str) -> None:
        sig = inspect.signature(handler)
        n_params = len(sig.parameters)
        if n_params >= 3:
            res = handler(topic, payload, client_id)
        elif n_params == 2:
            res = handler(topic, payload)
        elif n_params == 1:
            res = handler(payload)
        else:
            res = handler()
        if inspect.isawaitable(res):
            await res

    async def _dispatch_remote_and_handlers(
        self,
        topic: str,
        payload: bytes,
        client_id: str = "broker",
    ) -> None:
        # 1. Deliver to matching TCP subscribers
        for session in list(self._sessions):
            granted_qos: Optional[int] = None
            for sub_filter, qos in list(session.subscriptions.items()):
                if match_topic(sub_filter, topic):
                    granted_qos = qos if granted_qos is None else max(granted_qos, qos)
            if granted_qos is not None:
                pid = session.alloc_packet_id() if granted_qos > 0 else None
                pkt = encode_publish(topic, payload, qos=granted_qos, retain=False, packet_id=pid)
                try:
                    session.writer.write(pkt)
                    await session.writer.drain()
                except Exception:
                    pass

        # 2. Deliver to server-side @broker.handle() handlers
        for topic_filter, handler in list(self._handlers):
            if match_topic(topic_filter, topic):
                try:
                    await self._invoke_handler(handler, topic, payload, client_id)
                except Exception:
                    pass

    async def _publish_from_client(
        self,
        topic: str,
        payload: bytes,
        retain: bool,
        client_id: str,
    ) -> None:
        self._update_retained(topic, payload, retain)
        self._push_inproc(topic, payload)
        await self._dispatch_remote_and_handlers(topic, payload, client_id=client_id)

    async def _check_auth(self, pkt: MqttConnect) -> bool:
        if self._auth_fn is None:
            return True
        pw_str = pkt.password.decode("utf-8", errors="replace") if pkt.password is not None else None
        res = self._auth_fn(pkt.client_id, pkt.username, pw_str)
        if inspect.isawaitable(res):
            res = await res
        return bool(res)

    async def _on_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._client_tasks.add(task)
        session: Optional[_ClientSession] = None

        try:
            first_pkt = await read_packet(reader)
            if not isinstance(first_pkt, MqttConnect):
                return

            if not await self._check_auth(first_pkt):
                writer.write(encode_connack(CONNACK_NOT_AUTHORIZED))
                await writer.drain()
                return

            session = _ClientSession(first_pkt.client_id, reader, writer)
            if first_pkt.will_topic is not None:
                session.will_topic = first_pkt.will_topic
                session.will_message = first_pkt.will_message or b""
                session.will_qos = first_pkt.will_qos
                session.will_retain = first_pkt.will_retain

            self._sessions.add(session)
            writer.write(encode_connack(CONNACK_ACCEPTED))
            await writer.drain()

            while True:
                pkt = await read_packet(reader)

                if isinstance(pkt, MqttPublish):
                    if pkt.qos == 1 and pkt.packet_id is not None:
                        writer.write(encode_puback(pkt.packet_id))
                        await writer.drain()
                    await self._publish_from_client(
                        pkt.topic,
                        pkt.payload,
                        pkt.retain,
                        client_id=session.client_id,
                    )

                elif isinstance(pkt, MqttPuback):
                    # QoS 1 acknowledgement from client
                    pass

                elif isinstance(pkt, MqttSubscribe):
                    return_codes: List[int] = []
                    new_filters: List[Tuple[str, int]] = []
                    for topic_filter, req_qos in pkt.topics:
                        granted = min(req_qos, 1)
                        session.subscriptions[topic_filter] = granted
                        return_codes.append(granted)
                        new_filters.append((topic_filter, granted))

                    writer.write(encode_suback(pkt.packet_id, return_codes))
                    await writer.drain()

                    # Deliver retained messages matching new subscriptions
                    for topic_filter, granted in new_filters:
                        for r_topic, r_payload in list(self._retained.items()):
                            if match_topic(topic_filter, r_topic):
                                pid = session.alloc_packet_id() if granted > 0 else None
                                r_pkt = encode_publish(
                                    r_topic,
                                    r_payload,
                                    qos=granted,
                                    retain=True,
                                    packet_id=pid,
                                )
                                writer.write(r_pkt)
                    await writer.drain()

                elif isinstance(pkt, MqttUnsubscribe):
                    for topic_filter in pkt.topics:
                        session.subscriptions.pop(topic_filter, None)
                    writer.write(encode_unsuback(pkt.packet_id))
                    await writer.drain()

                elif isinstance(pkt, MqttPingreq):
                    writer.write(encode_pingresp())
                    await writer.drain()

                elif isinstance(pkt, MqttDisconnect):
                    session.clean_disconnect = True
                    break

        except (asyncio.IncompleteReadError, ConnectionError, OSError, MqttProtocolError):
            pass
        except asyncio.CancelledError:
            if session is not None:
                session.clean_disconnect = True
        finally:
            if session is not None:
                self._sessions.discard(session)
                if not session.clean_disconnect and session.will_topic is not None:
                    await self._publish_from_client(
                        session.will_topic,
                        session.will_message or b"",
                        session.will_retain,
                        client_id=session.client_id,
                    )
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
            if task is not None:
                self._client_tasks.discard(task)


__all__ = [
    "CONNECT",
    "CONNACK",
    "PUBLISH",
    "PUBACK",
    "SUBSCRIBE",
    "SUBACK",
    "UNSUBSCRIBE",
    "UNSUBACK",
    "PINGREQ",
    "PINGRESP",
    "DISCONNECT",
    "CONNACK_ACCEPTED",
    "CONNACK_BAD_CREDENTIALS",
    "CONNACK_NOT_AUTHORIZED",
    "MqttProtocolError",
    "MqttConnect",
    "MqttConnack",
    "MqttPublish",
    "MqttPuback",
    "MqttSubscribe",
    "MqttSuback",
    "MqttUnsubscribe",
    "MqttUnsuback",
    "MqttPingreq",
    "MqttPingresp",
    "MqttDisconnect",
    "match_topic",
    "encode_connect",
    "encode_connack",
    "encode_publish",
    "encode_puback",
    "encode_subscribe",
    "encode_suback",
    "encode_unsubscribe",
    "encode_unsuback",
    "encode_pingreq",
    "encode_pingresp",
    "encode_disconnect",
    "decode_packet",
    "read_packet",
    "MqttBroker",
]
