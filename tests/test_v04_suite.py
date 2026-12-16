"""Comprehensive v0.4.0 production suite tests for KilatPy."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import ssl
import subprocess
import time
from datetime import datetime, timezone

import httpx
import pytest

from hasapi import (
    CronScheduler,
    FastRequest,
    JobQueue,
    KilatPy,
    McpServer,
    MemoryStore,
    Store,
    Webhook,
    sign_webhook,
    verify_webhook,
    webhook_verifier,
)
from hasapi.iot import (
    CborRpcClient,
    CborRpcError,
    CborRpcServer,
    MqttBroker,
    MqttConnack,
    MqttPublish,
    MqttSuback,
    OP_BINARY,
    compute_accept_key,
    create_client_mtls_context,
    create_mtls_context,
    decode_packet,
    encode_connect,
    encode_disconnect,
    encode_publish,
    encode_subscribe,
    encode_ws_frame,
    mtls_auth,
    read_ws_frame,
)
from hasapi.jobs import _cron_matches, _parse_cron_expr


def make_client(app: KilatPy) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://testserver")


# ---------------------------------------------------------------------------
# 1. Unified Store Interface (MemoryStore TTL + Incr)
# ---------------------------------------------------------------------------


async def test_memory_store_ttl_and_incr():
    store = MemoryStore()
    assert isinstance(store, Store)

    await store.set("greeting", "hello")
    assert await store.get("greeting") == "hello"
    assert await store.delete("greeting") is True
    assert await store.delete("greeting") is False
    assert await store.get("greeting") is None

    # TTL expiration
    await store.set("ephemeral", {"ok": True}, ttl=0.05)
    assert await store.get("ephemeral") == {"ok": True}
    await asyncio.sleep(0.07)
    assert await store.get("ephemeral") is None

    # Atomic incr + TTL
    assert await store.incr("hits") == 1
    assert await store.incr("hits", delta=4) == 5
    assert await store.incr("hits", delta=-2) == 3

    assert await store.incr("rate", delta=1, ttl=0.05) == 1
    assert await store.incr("rate", delta=2) == 3
    await asyncio.sleep(0.07)
    assert await store.get("rate") is None
    assert await store.incr("rate", delta=1) == 1


# ---------------------------------------------------------------------------
# 2. Embedded Background Jobs, DLQ & CronScheduler
# ---------------------------------------------------------------------------


async def test_job_queue_retry_dlq_and_cron():
    queue = JobQueue(concurrency=2, base_delay=0.01, max_delay=0.05)
    attempts = {"flaky": 0, "doomed": 0}
    completed = []

    @queue.register("flaky_task")
    async def flaky_task(payload):
        attempts["flaky"] += 1
        if attempts["flaky"] < 3:
            raise RuntimeError("transient error")
        completed.append(payload)

    @queue.register("doomed_task")
    def doomed_task(payload):
        attempts["doomed"] += 1
        raise ValueError("permanent failure")

    await queue.start()
    try:
        await queue.enqueue("flaky_task", {"id": 42}, max_retries=3)
        await queue.enqueue("doomed_task", {"id": 99}, max_retries=2)
        await queue.join()
    finally:
        await queue.shutdown()

    assert attempts["flaky"] == 3
    assert completed == [{"id": 42}]

    assert attempts["doomed"] == 3  # 1 initial + 2 retries
    assert len(queue.dlq) == 1
    dlq_item = queue.dlq[0]
    assert dlq_item.name == "doomed_task"
    assert dlq_item.payload == {"id": 99}
    assert "ValueError: permanent failure" in (dlq_item.last_error or "")

    # CronScheduler interval + 5-field cron expression parsing/matching
    ticks = []
    scheduler = CronScheduler(check_interval=0.05)

    @scheduler.every(0.02, "heartbeat")
    async def on_tick():
        ticks.append(1)

    parsed = _parse_cron_expr("*/15 9-17 * 1,6 1-5")
    assert _cron_matches(parsed, datetime(2026, 6, 15, 10, 30, tzinfo=timezone.utc))
    assert not _cron_matches(parsed, datetime(2026, 6, 15, 10, 31, tzinfo=timezone.utc))
    assert not _cron_matches(parsed, datetime(2026, 6, 15, 20, 30, tzinfo=timezone.utc))

    scheduler.schedule("0 * * * *", "hourly", lambda: None)

    await scheduler.start()
    await asyncio.sleep(0.07)
    await scheduler.stop()
    assert len(ticks) >= 2


# ---------------------------------------------------------------------------
# 3. Signed Webhook Engine (HMAC-SHA256 + Anti-Replay + Middleware)
# ---------------------------------------------------------------------------


async def test_webhook_sign_verify_antireplay_and_middleware():
    secret = "whsec_kilat_super_secret"
    payload = b'{"event":"invoice.paid","amount":5000}'
    now = 1_700_000_000

    sig_header = sign_webhook(payload, secret, timestamp=now)
    assert sig_header.startswith(f"t={now},v1=")
    assert verify_webhook(payload, sig_header, secret, tolerance=300, now=now + 10)
    assert not verify_webhook(payload, sig_header, "wrong_secret", tolerance=300, now=now)
    assert not verify_webhook(b'{"tampered":true}', sig_header, secret, tolerance=300, now=now)
    # Anti-replay window exceeded
    assert not verify_webhook(payload, sig_header, secret, tolerance=300, now=now + 301)

    app = KilatPy(docs=False)
    app.use(webhook_verifier(secret, tolerance=300))

    @app.post("/hooks/stripe")
    async def stripe_hook(request: FastRequest):
        return {"received": await request.json()}

    async with make_client(app) as client:
        r_missing = await client.post("/hooks/stripe", content=payload)
        assert r_missing.status_code == 401

        r_bad = await client.post(
            "/hooks/stripe",
            content=payload,
            headers={"X-Webhook-Signature": "t=100,v1=deadbeef"},
        )
        assert r_bad.status_code == 401

        live_sig = Webhook.sign(payload, secret)
        r_ok = await client.post(
            "/hooks/stripe",
            content=payload,
            headers={"X-Webhook-Signature": live_sig},
        )
        assert r_ok.status_code == 200
        assert r_ok.json() == {"received": {"event": "invoice.paid", "amount": 5000}}


# ---------------------------------------------------------------------------
# 4. AI-Native Parity: Model Context Protocol (MCP) Server
# ---------------------------------------------------------------------------


async def test_mcp_server_jsonrpc_and_sse():
    mcp = McpServer(name="kilat-ai", version="0.4.0")

    @mcp.tool(
        name="add_numbers",
        description="Add two integers",
        input_schema={
            "type": "object",
            "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
            "required": ["a", "b"],
        },
    )
    async def add_numbers(a: int, b: int) -> str:
        return str(a + b)

    @mcp.resource(uri="config://app", name="app_config", mime_type="application/json")
    def read_config() -> dict:
        return {"env": "prod", "version": "0.4.0"}

    @mcp.prompt(name="summarize", description="Summarize text")
    def summarize_prompt(topic: str = "general") -> str:
        return f"Summarize {topic}."

    app = KilatPy(docs=False)
    mcp.mount(app, path="/mcp")

    async with make_client(app) as client:
        # initialize
        r = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
        assert r.status_code == 200
        data = r.json()
        assert data["result"]["serverInfo"] == {"name": "kilat-ai", "version": "0.4.0"}
        assert "tools" in data["result"]["capabilities"]

        # notifications/initialized
        r_notif = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        assert r_notif.status_code == 202

        # ping
        r_ping = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 2, "method": "ping"},
        )
        assert r_ping.json()["result"] == {}

        # tools/list
        r_tools = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
        )
        tools = r_tools.json()["result"]["tools"]
        assert len(tools) == 1
        assert tools[0]["name"] == "add_numbers"

        # tools/call
        r_call = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "add_numbers", "arguments": {"a": 19, "b": 23}},
            },
        )
        assert r_call.json()["result"]["content"] == [{"type": "text", "text": "42"}]

        # resources/list & resources/read
        r_res_list = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 5, "method": "resources/list"},
        )
        assert r_res_list.json()["result"]["resources"][0]["uri"] == "config://app"

        r_res_read = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 6,
                "method": "resources/read",
                "params": {"uri": "config://app"},
            },
        )
        content_item = r_res_read.json()["result"]["contents"][0]
        assert content_item["mimeType"] == "application/json"
        assert json.loads(content_item["text"]) == {"env": "prod", "version": "0.4.0"}

        # prompts/list
        r_prompts = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 7, "method": "prompts/list"},
        )
        assert r_prompts.json()["result"]["prompts"][0]["name"] == "summarize"

        # GET SSE stream initial endpoint event (close stream cleanly so ASGITransport finishes)
        async def _close_soon():
            await asyncio.sleep(0.05)
            mcp.close()

        closer = asyncio.create_task(_close_soon())
        async with client.stream("GET", "/mcp") as sse_resp:
            assert sse_resp.status_code == 200
            lines = []
            async for line in sse_resp.aiter_lines():
                if line:
                    lines.append(line)
            assert "event: endpoint" in lines
            assert "data: /mcp" in lines
        await closer


# ---------------------------------------------------------------------------
# 5. MQTT over WebSockets (RFC 6455 Handshake + Binary Frames)
# ---------------------------------------------------------------------------


async def test_mqtt_over_websockets_pubsub():
    broker = MqttBroker()
    await broker.start_ws("127.0.0.1", 0)
    ws_port = broker.ws_port
    assert ws_port > 0

    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", ws_port)
        ws_key = "dGhlIHNhbXBsZSBub25jZQ=="
        upgrade_req = (
            f"GET /mqtt HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{ws_port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            f"Sec-WebSocket-Protocol: mqtt\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        writer.write(upgrade_req)
        await writer.drain()

        resp_head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
        assert "101 Switching Protocols" in resp_head
        assert f"Sec-WebSocket-Accept: {compute_accept_key(ws_key)}" in resp_head
        assert "Sec-WebSocket-Protocol: mqtt" in resp_head

        # Send masked MQTT CONNECT over WS binary frame
        writer.write(encode_ws_frame(encode_connect("ws-client-1"), OP_BINARY, mask=True))
        await writer.drain()

        op, payload, fin = await read_ws_frame(reader)
        assert op == OP_BINARY and fin
        pkt, _ = decode_packet(payload)
        assert isinstance(pkt, MqttConnack)

        # Subscribe to sensors/#
        writer.write(
            encode_ws_frame(encode_subscribe(1, [("sensors/#", 0)]), OP_BINARY, mask=True)
        )
        await writer.drain()
        op, payload, _ = await read_ws_frame(reader)
        assert op == OP_BINARY
        suback, _ = decode_packet(payload)
        assert isinstance(suback, MqttSuback)

        # Publish via WS and receive routed PUBLISH back over WS
        writer.write(
            encode_ws_frame(
                encode_publish("sensors/temp", b'{"c":27.5}', qos=0),
                OP_BINARY,
                mask=True,
            )
        )
        await writer.drain()

        op, payload, _ = await read_ws_frame(reader)
        assert op == OP_BINARY
        pub, _ = decode_packet(payload)
        assert isinstance(pub, MqttPublish)
        assert pub.topic == "sensors/temp"
        assert pub.payload == b'{"c":27.5}'

        writer.write(encode_ws_frame(encode_disconnect(), OP_BINARY, mask=True))
        await writer.drain()
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass
        await broker.close()


# ---------------------------------------------------------------------------
# 6. mTLS Context & Middleware
# ---------------------------------------------------------------------------


async def test_mtls_context_and_middleware(tmp_path):
    openssl = shutil.which("openssl")
    if openssl:
        ca_key = tmp_path / "ca.key"
        ca_crt = tmp_path / "ca.crt"
        srv_key = tmp_path / "srv.key"
        srv_csr = tmp_path / "srv.csr"
        srv_crt = tmp_path / "srv.crt"
        cli_key = tmp_path / "cli.key"
        cli_csr = tmp_path / "cli.csr"
        cli_crt = tmp_path / "cli.crt"

        subprocess.run(
            [
                openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-keyout", str(ca_key), "-out", str(ca_crt),
                "-days", "1", "-subj", "/CN=KilatCA",
            ],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                openssl, "req", "-newkey", "rsa:2048", "-nodes",
                "-keyout", str(srv_key), "-out", str(srv_csr),
                "-subj", "/CN=localhost",
            ],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                openssl, "x509", "-req", "-in", str(srv_csr),
                "-CA", str(ca_crt), "-CAkey", str(ca_key), "-CAcreateserial",
                "-out", str(srv_crt), "-days", "1",
            ],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                openssl, "req", "-newkey", "rsa:2048", "-nodes",
                "-keyout", str(cli_key), "-out", str(cli_csr),
                "-subj", "/CN=edge-device-01",
            ],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                openssl, "x509", "-req", "-in", str(cli_csr),
                "-CA", str(ca_crt), "-CAkey", str(ca_key), "-CAcreateserial",
                "-out", str(cli_crt), "-days", "1",
            ],
            check=True,
            capture_output=True,
        )

        srv_ctx = create_mtls_context(str(srv_crt), str(srv_key), str(ca_crt))
        assert isinstance(srv_ctx, ssl.SSLContext)
        assert srv_ctx.verify_mode == ssl.CERT_REQUIRED

        cli_ctx = create_client_mtls_context(
            str(ca_crt), str(cli_crt), str(cli_key), check_hostname=False
        )

        broker = MqttBroker()
        await broker.start("127.0.0.1", 0, ssl_context=srv_ctx)
        try:
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", broker.port, ssl=cli_ctx
            )
            writer.write(encode_connect("mtls-device"))
            await writer.drain()
            raw_ack = await asyncio.wait_for(reader.read(64), timeout=2.0)
            ack, _ = decode_packet(raw_ack)
            assert isinstance(ack, MqttConnack)
            writer.write(encode_disconnect())
            await writer.drain()
            writer.close()
            await writer.wait_closed()
        finally:
            await broker.close()

    # HTTP mTLS middleware
    app = KilatPy(docs=False)
    app.use(mtls_auth(allowed_cns=["edge-device-01"]))

    @app.get("/secure/telemetry")
    async def telemetry(request: FastRequest):
        return {"device": request.state["client_cert_cn"]}

    async with make_client(app) as client:
        r_no_cert = await client.get("/secure/telemetry")
        assert r_no_cert.status_code == 401

        r_bad_cn = await client.get(
            "/secure/telemetry", headers={"X-Client-Cert-CN": "rogue-node"}
        )
        assert r_bad_cn.status_code == 403

        r_ok = await client.get(
            "/secure/telemetry", headers={"X-Client-Cert-CN": "edge-device-01"}
        )
        assert r_ok.status_code == 200
        assert r_ok.json() == {"device": "edge-device-01"}


# ---------------------------------------------------------------------------
# 7. CBOR-RPC Server & Client Roundtrip
# ---------------------------------------------------------------------------


async def test_cbor_rpc_roundtrip():
    rpc = CborRpcServer()

    @rpc.register("math.mul")
    def multiply(a: int, b: int) -> int:
        return a * b

    @rpc.register("sensor.echo")
    async def echo(device: str, values: list) -> dict:
        return {"device": device, "count": len(values)}

    app = KilatPy(docs=False)
    rpc.mount(app, path="/rpc")

    async with make_client(app) as http_client:
        async def asgi_transport(raw: bytes) -> bytes:
            resp = await http_client.post(
                "/rpc",
                content=raw,
                headers={"Content-Type": "application/cbor"},
            )
            assert resp.status_code == 200
            assert resp.headers["content-type"] == "application/cbor"
            return resp.content

        client = CborRpcClient(transport=asgi_transport)
        assert await client.call("math.mul", [6, 7]) == 42
        assert await client.call(
            "sensor.echo", {"device": "esp32-s3", "values": [1, 2, 3]}
        ) == {"device": "esp32-s3", "count": 3}

        with pytest.raises(CborRpcError) as exc_info:
            await client.call("unknown.method")
        assert exc_info.value.code == -32601
