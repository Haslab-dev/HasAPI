"""Comprehensive tests for KilatPy opt-in IoT package (`hasapi.iot`)."""

import asyncio
import hashlib
import json
import pytest
import httpx

from hasapi import KilatPy
from hasapi.iot import (
    ACK,
    CODE_CONTENT,
    CODE_CREATED,
    CODE_INTERNAL_ERROR,
    CODE_NOT_FOUND,
    CON,
    CONNACK_ACCEPTED,
    CONNACK_NOT_AUTHORIZED,
    CONTENT_FORMAT_CBOR,
    GET,
    POST,
    CborError,
    CoapMessage,
    CoapRouter,
    MqttBroker,
    MqttConnack,
    MqttPingresp,
    MqttPuback,
    MqttPublish,
    MqttSuback,
    MqttUnsuback,
    ShadowStore,
    build_coap_request,
    cbor_decode,
    cbor_encode,
    decode_coap,
    encode_coap,
    encode_connect,
    encode_disconnect,
    encode_pingreq,
    encode_publish,
    encode_subscribe,
    encode_unsubscribe,
    match_topic,
    read_packet,
    register_ota_routes,
)


# ---------------------------------------------------------------------------
# 1. CBOR Tests
# ---------------------------------------------------------------------------


def test_cbor_roundtrip_and_errors():
    samples = [
        None,
        True,
        False,
        0,
        1,
        23,
        24,
        255,
        256,
        65535,
        65536,
        2**32 + 7,
        -1,
        -24,
        -25,
        -1000,
        -(2**32),
        0.0,
        3.141592653589793,
        -42.5,
        "",
        "kilatpy-iot-⚡",
        b"",
        b"\x00\x01\xfe\xff",
        [],
        [1, "two", True, None, -5, b"bin"],
        {
            "temp": 26.5,
            "ok": True,
            "tags": ["esp32", "cbor"],
            "raw": b"\xde\xad\xbe\xef",
            1: "int-key",
        },
    ]
    for val in samples:
        encoded = cbor_encode(val)
        decoded = cbor_decode(encoded)
        assert decoded == val
        if isinstance(val, bool):
            assert type(decoded) is bool

    with pytest.raises(CborError):
        cbor_decode(b"")

    with pytest.raises(CborError):
        cbor_decode(cbor_encode(42) + b"\x00")


# ---------------------------------------------------------------------------
# 2. MQTT Wildcard Tests
# ---------------------------------------------------------------------------


def test_mqtt_topic_wildcards():
    assert match_topic("sensors/living/temp", "sensors/living/temp") is True
    assert match_topic("sensors/+/temp", "sensors/living/temp") is True
    assert match_topic("sensors/+/temp", "sensors/living/humidity") is False
    assert match_topic("sensors/#", "sensors/living/temp") is True
    assert match_topic("sensors/#", "sensors") is True
    assert match_topic("sensors/+/+", "sensors/a/b") is True
    assert match_topic("sensors/+/+", "sensors/a") is False
    assert match_topic("sensors/#/temp", "sensors/a/temp") is False
    # MQTT 3.1.1 Section 4.7.2: $-prefixed topics
    assert match_topic("#", "$SYS/broker/clients") is False
    assert match_topic("+/broker/clients", "$SYS/broker/clients") is False
    assert match_topic("$things/+/shadow/#", "$things/dev1/shadow/update/delta") is True


# ---------------------------------------------------------------------------
# 3. Real TCP MqttBroker Tests
# ---------------------------------------------------------------------------


async def _mqtt_connect(
    port: int,
    client_id: str,
    username: str | None = None,
    password: str | None = None,
    will_topic: str | None = None,
    will_message: bytes | None = None,
):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(
        encode_connect(
            client_id=client_id,
            username=username,
            password=password,
            will_topic=will_topic,
            will_message=will_message,
        )
    )
    await writer.drain()
    connack = await asyncio.wait_for(read_packet(reader), timeout=2.0)
    assert isinstance(connack, MqttConnack)
    return reader, writer, connack


async def test_mqtt_broker_tcp_pubsub_qos_retain_and_handle():
    broker = MqttBroker()
    handled = []

    @broker.handle("sensors/+/temp")
    async def on_temp(topic: str, payload: bytes, client_id: str):
        handled.append((topic, payload.decode(), client_id))

    await broker.start("127.0.0.1", 0)
    try:
        # Subscriber client
        s_reader, s_writer, s_ack = await _mqtt_connect(broker.port, "sub-1")
        assert s_ack.return_code == CONNACK_ACCEPTED

        s_writer.write(encode_subscribe(1, [("sensors/#", 1)]))
        await s_writer.drain()
        suback = await asyncio.wait_for(read_packet(s_reader), timeout=2.0)
        assert isinstance(suback, MqttSuback)
        assert suback.packet_id == 1
        assert suback.return_codes == [1]

        # Publisher client sends QoS 0 and QoS 1 + Retained
        p_reader, p_writer, p_ack = await _mqtt_connect(broker.port, "pub-1")
        assert p_ack.return_code == CONNACK_ACCEPTED

        # QoS 0 publish
        p_writer.write(encode_publish("sensors/room1/temp", "24.5", qos=0))
        await p_writer.drain()

        msg1 = await asyncio.wait_for(read_packet(s_reader), timeout=2.0)
        assert isinstance(msg1, MqttPublish)
        assert msg1.topic == "sensors/room1/temp"
        assert msg1.payload == b"24.5"

        # QoS 1 publish with retain
        p_writer.write(encode_publish("sensors/room2/temp", "26.0", qos=1, retain=True, packet_id=42))
        await p_writer.drain()

        puback = await asyncio.wait_for(read_packet(p_reader), timeout=2.0)
        assert isinstance(puback, MqttPuback)
        assert puback.packet_id == 42

        msg2 = await asyncio.wait_for(read_packet(s_reader), timeout=2.0)
        assert isinstance(msg2, MqttPublish)
        assert msg2.topic == "sensors/room2/temp"
        assert msg2.payload == b"26.0"

        # Ping / Pong
        p_writer.write(encode_pingreq())
        await p_writer.drain()
        pingresp = await asyncio.wait_for(read_packet(p_reader), timeout=2.0)
        assert isinstance(pingresp, MqttPingresp)

        # Late subscriber receives retained message
        l_reader, l_writer, l_ack = await _mqtt_connect(broker.port, "late-1")
        assert l_ack.return_code == CONNACK_ACCEPTED
        l_writer.write(encode_subscribe(7, [("sensors/room2/temp", 0)]))
        await l_writer.drain()
        assert isinstance(await asyncio.wait_for(read_packet(l_reader), timeout=2.0), MqttSuback)
        ret_msg = await asyncio.wait_for(read_packet(l_reader), timeout=2.0)
        assert isinstance(ret_msg, MqttPublish)
        assert ret_msg.retain is True
        assert ret_msg.payload == b"26.0"

        # Unsubscribe
        s_writer.write(encode_unsubscribe(2, ["sensors/#"]))
        await s_writer.drain()
        unsuback = await asyncio.wait_for(read_packet(s_reader), timeout=2.0)
        assert isinstance(unsuback, MqttUnsuback)
        assert unsuback.packet_id == 2

        # Server-side @broker.handle() received both messages
        assert handled == [
            ("sensors/room1/temp", "24.5", "pub-1"),
            ("sensors/room2/temp", "26.0", "pub-1"),
        ]

        for w in (s_writer, p_writer, l_writer):
            w.write(encode_disconnect())
            await w.drain()
            w.close()
    finally:
        await broker.close()


async def test_mqtt_broker_lwt_and_auth():
    broker = MqttBroker()

    @broker.on_auth
    def check_auth(client_id: str, username: str | None, password: str | None) -> bool:
        return username == "device" and password == "secret"

    await broker.start("127.0.0.1", 0)
    try:
        # Auth rejection
        b_reader, b_writer, b_ack = await _mqtt_connect(
            broker.port, "bad-dev", username="device", password="wrong"
        )
        assert b_ack.return_code == CONNACK_NOT_AUTHORIZED
        b_writer.close()

        # Observer subscribes to LWT topic
        o_reader, o_writer, o_ack = await _mqtt_connect(
            broker.port, "obs-1", username="device", password="secret"
        )
        assert o_ack.return_code == CONNACK_ACCEPTED
        o_writer.write(encode_subscribe(1, [("devices/+/status", 0)]))
        await o_writer.drain()
        await asyncio.wait_for(read_packet(o_reader), timeout=2.0)

        # Device with LWT drops connection without DISCONNECT
        d_reader, d_writer, d_ack = await _mqtt_connect(
            broker.port,
            "dev-1",
            username="device",
            password="secret",
            will_topic="devices/dev-1/status",
            will_message=b"offline",
        )
        assert d_ack.return_code == CONNACK_ACCEPTED
        d_writer.close()
        await d_writer.wait_closed()

        lwt_msg = await asyncio.wait_for(read_packet(o_reader), timeout=2.0)
        assert isinstance(lwt_msg, MqttPublish)
        assert lwt_msg.topic == "devices/dev-1/status"
        assert lwt_msg.payload == b"offline"

        o_writer.write(encode_disconnect())
        await o_writer.drain()
        o_writer.close()
    finally:
        await broker.close()


# ---------------------------------------------------------------------------
# 4. Real UDP CoapRouter Tests
# ---------------------------------------------------------------------------


class _UdpClientProtocol(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.queue: asyncio.Queue[bytes] = asyncio.Queue()

    def datagram_received(self, data: bytes, addr) -> None:
        self.queue.put_nowait(data)


async def _coap_exchange(port: int, req: CoapMessage) -> CoapMessage:
    loop = asyncio.get_running_loop()
    transport, proto = await loop.create_datagram_endpoint(
        _UdpClientProtocol,
        remote_addr=("127.0.0.1", port),
    )
    try:
        transport.sendto(encode_coap(req))
        raw = await asyncio.wait_for(proto.queue.get(), timeout=2.0)
        return decode_coap(raw)
    finally:
        transport.close()


async def test_coap_router_udp_and_codec():
    router = CoapRouter()

    @router.get("/sensors/:id")
    async def get_sensor(req):
        return {"id": req.param("id"), "unit": req.query.get("unit", "C"), "value": 25.3}

    @router.post("/actuators/:id")
    async def post_actuator(req):
        data = req.cbor()
        return (CODE_CREATED, cbor_encode({"ack": req.param("id"), "state": data["on"]}), CONTENT_FORMAT_CBOR)

    @router.get("/boom")
    async def boom():
        raise RuntimeError("sensor fault")

    await router.start("127.0.0.1", 0)
    try:
        # CON GET with :id + query -> ACK 2.05
        req1 = build_coap_request(
            GET,
            "/sensors/temp-01",
            msg_type=CON,
            message_id=0x1234,
            token=b"\xaa\xbb",
            query={"unit": "F"},
            observe=0,
        )
        resp1 = await _coap_exchange(router.port, req1)
        assert resp1.msg_type == ACK
        assert resp1.code == CODE_CONTENT
        assert resp1.message_id == 0x1234
        assert resp1.token == b"\xaa\xbb"
        assert json.loads(resp1.payload.decode()) == {"id": "temp-01", "unit": "F", "value": 25.3}

        # CON POST with CBOR payload -> ACK 2.01
        req2 = build_coap_request(
            POST,
            "/actuators/relay-1",
            payload={"on": True},
            content_format=CONTENT_FORMAT_CBOR,
            message_id=0x2222,
            token=b"\x01",
        )
        resp2 = await _coap_exchange(router.port, req2)
        assert resp2.msg_type == ACK
        assert resp2.code == CODE_CREATED
        assert cbor_decode(resp2.payload) == {"ack": "relay-1", "state": True}

        # 4.04 Not Found
        req3 = build_coap_request(GET, "/unknown/path", message_id=0x3333, token=b"\x02")
        resp3 = await _coap_exchange(router.port, req3)
        assert resp3.msg_type == ACK
        assert resp3.code == CODE_NOT_FOUND

        # 5.00 Internal Server Error
        req4 = build_coap_request(GET, "/boom", message_id=0x4444, token=b"\x03")
        resp4 = await _coap_exchange(router.port, req4)
        assert resp4.msg_type == ACK
        assert resp4.code == CODE_INTERNAL_ERROR
    finally:
        await router.close()


# ---------------------------------------------------------------------------
# 5. ShadowStore + MQTT Delta + OTA Routes Tests
# ---------------------------------------------------------------------------


async def test_shadow_store_mqtt_delta_and_sse_bridge():
    broker = MqttBroker()
    shadow = ShadowStore(broker=broker)

    await broker.start("127.0.0.1", 0)
    try:
        sub_gen = broker.subscribe("$things/esp32-1/shadow/update/delta")
        sse_gen = broker.sse_bridge("$things/+/shadow/update/delta")

        # Prime generators so their queues are registered
        sub_task = asyncio.create_task(anext(sub_gen))
        sse_task = asyncio.create_task(anext(sse_gen))
        await asyncio.sleep(0)

        shadow.update_reported("esp32-1", {"led": False, "fw": "1.0.0"})
        doc = shadow.update_desired("esp32-1", {"led": True, "fw": "1.0.0"})
        assert doc["delta"] == {"led": True}
        assert doc["version"] == 2

        topic, raw_payload = await asyncio.wait_for(sub_task, timeout=2.0)
        assert topic == "$things/esp32-1/shadow/update/delta"
        assert json.loads(raw_payload.decode()) == {"state": {"led": True}, "version": 2}

        sse_frame = await asyncio.wait_for(sse_task, timeout=2.0)
        assert sse_frame.startswith("event: mqtt\ndata: ")
        assert "$things/esp32-1/shadow/update/delta" in sse_frame

        await sub_gen.aclose()
        await sse_gen.aclose()
    finally:
        await broker.close()


async def test_ota_routes_manifest_and_byte_range(tmp_path):
    fw_bytes = b"KILATPY-FIRMWARE-V2"
    (tmp_path / "esp32-v2.bin").write_bytes(fw_bytes)

    app = KilatPy(docs=False)
    register_ota_routes(app, prefix="/ota", firmware_dir=tmp_path)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        r_manifest = await client.get("/ota/manifest.json")
        assert r_manifest.status_code == 200
        manifest = r_manifest.json()
        assert manifest["files"] == [
            {
                "name": "esp32-v2.bin",
                "size": len(fw_bytes),
                "sha256": hashlib.sha256(fw_bytes).hexdigest(),
            }
        ]

        r_full = await client.get("/ota/firmware/esp32-v2.bin")
        assert r_full.status_code == 200
        assert r_full.content == fw_bytes

        r_range = await client.get("/ota/firmware/esp32-v2.bin", headers={"Range": "bytes=0-6"})
        assert r_range.status_code == 206
        assert r_range.headers["content-range"] == f"bytes 0-6/{len(fw_bytes)}"
        assert r_range.content == b"KILATPY"

        r_missing = await client.get("/ota/firmware/nope.bin")
        assert r_missing.status_code == 404
