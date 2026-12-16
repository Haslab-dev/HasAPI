"""
KilatPy v0.5.0 Full-Stack Production Suite Tests:
- KilatDB (sqlite3 async, QueryBuilder, dialects, Pydantic mapping, tx rollback, Migrator, SqliteStore)
- Auth & Identity Suite (OAuth2 + PKCE, JWKSVerifier + Store cache, RBAC middleware, RefreshTokenManager reuse detection)
- Unified Object Storage (LocalStorage + path traversal guard, S3Storage AWS SigV4 signing & presign)
- WebSocket RoomHub (join, leave, broadcast, presence)
- Security Hardening & Adversarial Malformed-Packet Fuzz Tests (CBOR, CoAP, MQTT, WS)
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import random
import struct
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pytest
from pydantic import BaseModel

from hasapi import (
    HasAPI,
    JWKSVerifier,
    KilatDB,
    LocalStorage,
    MemoryStore,
    Migrator,
    OAuth2Client,
    QueryBuilder,
    RefreshTokenManager,
    RoomHub,
    S3Storage,
    SqliteStore,
    TokenReuseError,
    TokenVerificationError,
    generate_pkce,
    require_permission,
    require_role,
)
from hasapi.iot import (
    CborError,
    CoapProtocolError,
    MqttProtocolError,
    cbor_decode,
    decode_coap_packet,
    decode_packet,
    read_ws_frame,
)


class UserModel(BaseModel):
    id: int
    name: str
    email: str
    deleted_at: str | None = None


# ---------------------------------------------------------------------------
# 1. KilatDB, QueryBuilder, Migrator, SqliteStore
# ---------------------------------------------------------------------------


async def test_kilatdb_crud_querybuilder_pydantic_and_tx_rollback():
    slow_queries: list[tuple[str, float]] = []

    def on_slow(sql: str, params: tuple, ms: float) -> None:
        slow_queries.append((sql, ms))

    async with KilatDB(":memory:", slow_query_ms=0.0, slow_query_logger=on_slow) as db:
        assert await db.ping() is True
        await db.execute(
            """
            CREATE TABLE users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE,
                deleted_at TEXT
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                total INTEGER NOT NULL
            )
            """
        )

        # Insert + Upsert + Pydantic v2 mapping
        await db.query("users").insert({"id": 1, "name": "Alice", "email": "alice@example.com"}).execute()
        await db.query("users").upsert(
            {"id": 1, "name": "Alice Updated", "email": "alice@example.com"},
            conflict_cols="id",
        ).execute()
        await db.query("users").insert(
            [
                {"id": 2, "name": "Bob", "email": "bob@example.com"},
                {"id": 3, "name": "Carol", "email": "carol@example.com"},
            ]
        ).execute()

        user = await db.query("users", model_cls=UserModel).where("id = ?", 1).first()
        assert isinstance(user, UserModel)
        assert user.name == "Alice Updated"

        # Cursor pagination + order + limit
        page = (
            await db.query("users", model_cls=UserModel)
            .select("id", "name", "email", "deleted_at")
            .cursor_after("id", 1, "ASC")
            .limit(2)
            .all()
        )
        assert [u.id for u in page] == [2, 3]

        # Join query
        await db.query("orders").insert({"user_id": 2, "total": 500}).execute()
        joined = (
            await db.query("users")
            .select("users.name", "orders.total")
            .join("orders", "orders.user_id = users.id")
            .where("users.id = ?", 2)
            .all()
        )
        assert joined == [{"name": "Bob", "total": 500}]

        # Soft delete + hard delete
        await db.query("users").soft_delete().where("id = ?", 3).execute()
        carol = await db.query("users", model_cls=UserModel).where("id = ?", 3).first()
        assert carol is not None and carol.deleted_at is not None

        await db.query("users").delete().where("id = ?", 3).execute()
        assert await db.query("users").where("id = ?", 3).first() is None

        # Transaction auto-rollback on exception
        with pytest.raises(RuntimeError, match="boom"):
            async with db.tx():
                await db.query("users").insert({"id": 99, "name": "Ghost", "email": "g@example.com"}).execute()
                raise RuntimeError("boom")
        assert await db.query("users").where("id = ?", 99).first() is None

        assert len(slow_queries) > 0


def test_querybuilder_dialects():
    pg_sql, pg_params = (
        QueryBuilder("items", dialect="postgres")
        .select("id", "name")
        .where("active = ? AND price > ?", True, 10)
        .cursor_after("id", 5, "ASC")
        .limit(10, offset=20)
        .build()
    )
    assert pg_sql == (
        "SELECT id, name FROM items WHERE (active = $1 AND price > $2) AND (id > $3) "
        "ORDER BY id ASC LIMIT 10 OFFSET 20"
    )
    assert pg_params == (True, 10, 5)

    pg_upsert, _ = (
        QueryBuilder("items", dialect="postgres")
        .upsert({"id": 1, "name": "X"}, conflict_cols=["id"])
        .build()
    )
    assert "ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name" in pg_upsert

    my_sql, my_params = (
        QueryBuilder("items", dialect="mysql")
        .upsert({"id": 1, "name": "X"}, conflict_cols=["id"])
        .build()
    )
    assert my_sql == "INSERT INTO items (id, name) VALUES (%s, %s) ON DUPLICATE KEY UPDATE name = VALUES(name)"
    assert my_params == (1, "X")


async def test_migrator_up_and_down(tmp_path: Path):
    mig_dir = tmp_path / "migrations"
    mig_dir.mkdir()
    (mig_dir / "0001_create_notes.up.sql").write_text(
        "CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT NOT NULL);",
        encoding="utf-8",
    )
    (mig_dir / "0001_create_notes.down.sql").write_text(
        "DROP TABLE notes;",
        encoding="utf-8",
    )
    (mig_dir / "0002_add_tags.up.sql").write_text(
        "ALTER TABLE notes ADD COLUMN tag TEXT DEFAULT 'general';",
        encoding="utf-8",
    )
    (mig_dir / "0002_add_tags.down.sql").write_text(
        "ALTER TABLE notes DROP COLUMN tag;",
        encoding="utf-8",
    )

    async with KilatDB(":memory:") as db:
        migrator = Migrator(db, mig_dir)
        applied = await migrator.up()
        assert applied == ["0001", "0002"]
        assert await migrator.applied() == ["0001", "0002"]

        await db.execute("INSERT INTO notes (id, body) VALUES (?, ?)", (1, "hello"))
        row = await db.fetch_one("SELECT * FROM notes WHERE id = ?", (1,))
        assert row == {"id": 1, "body": "hello", "tag": "general"}

        rolled = await migrator.down(steps=2)
        assert rolled == ["0002", "0001"]
        assert await migrator.applied() == []


async def test_sqlite_store_ttl_and_incr(tmp_path: Path):
    db_file = tmp_path / "store.sqlite3"
    store = SqliteStore(str(db_file))
    try:
        await store.set("session:1", {"user": "alice"}, ttl=5.0)
        assert await store.get("session:1") == {"user": "alice"}

        await store.set("ephemeral", "gone", ttl=0.05)
        await asyncio.sleep(0.08)
        assert await store.get("ephemeral") is None

        assert await store.incr("hits", 2) == 2
        assert await store.incr("hits", 3) == 5
        assert await store.delete("hits") is True
        assert await store.delete("hits") is False

        await store.set("flag", True)
        with pytest.raises(TypeError):
            await store.incr("flag")
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# 2. Auth & Identity Suite
# ---------------------------------------------------------------------------


def test_oauth2_pkce_and_provider_presets():
    verifier, challenge = generate_pkce()
    assert 43 <= len(verifier) <= 128
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    assert challenge == expected

    google = OAuth2Client.google("cid-g", redirect_uri="https://app.test/cb")
    url = google.auth_url(state="st123", code_challenge=challenge)
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    assert parsed.netloc == "accounts.google.com"
    assert qs["code_challenge"] == [challenge]
    assert qs["code_challenge_method"] == ["S256"]
    assert qs["state"] == ["st123"]

    assert "github.com" in OAuth2Client.github("cid-gh").authorize_url
    assert "login.microsoftonline.com" in OAuth2Client.microsoft("cid-ms", tenant="mytenant").authorize_url
    kc = OAuth2Client.keycloak("https://sso.example.com", "prod", "cid-kc")
    assert kc.authorize_url == "https://sso.example.com/realms/prod/protocol/openid-connect/auth"


async def test_jwks_verifier_store_cache_and_hmac():
    secret = "super-secret-hmac-key-for-testing-32b"
    token = jwt.encode({"sub": "u-1", "roles": ["admin"], "iss": "kilat"}, secret, algorithm="HS256")
    verifier = JWKSVerifier(hmac_secret=secret, issuer="kilat", algorithms=["HS256"])
    claims = await verifier.verify(token)
    assert claims["sub"] == "u-1"

    # Test JWKS caching via Store using a mock fetcher + oct JWK
    fetch_count = 0
    b64_k = base64.urlsafe_b64encode(secret.encode("utf-8")).rstrip(b"=").decode("ascii")

    async def fake_fetcher(uri: str) -> dict:
        nonlocal fetch_count
        fetch_count += 1
        return {"keys": [{"kty": "oct", "kid": "k1", "alg": "HS256", "k": b64_k}]}

    store = MemoryStore()
    jwks_verifier = JWKSVerifier(
        jwks_uri="https://auth.example.com/.well-known/jwks.json",
        store=store,
        cache_ttl=60.0,
        algorithms=["HS256"],
        fetcher=fake_fetcher,
    )
    tok_kid = jwt.encode({"sub": "u-2"}, secret, algorithm="HS256", headers={"kid": "k1"})
    c1 = await jwks_verifier.verify(tok_kid)
    c2 = await jwks_verifier.verify(tok_kid)
    assert c1["sub"] == "u-2" and c2["sub"] == "u-2"
    assert fetch_count == 1  # Second call hit Store cache

    with pytest.raises(TokenVerificationError):
        await jwks_verifier.verify("not.a.jwt")


async def test_rbac_middleware():
    async def inject_user(request, call_next):
        role_hdr = request.get_header("x-test-roles", "")
        perm_hdr = request.get_header("x-test-perms", "")
        if role_hdr or perm_hdr:
            request.state["user"] = {
                "roles": [r for r in role_hdr.split(",") if r],
                "permissions": [p for p in perm_hdr.split(",") if p],
            }
        return await call_next(request)

    admin_app = HasAPI()
    admin_app.use(inject_user)
    admin_app.use(require_role("admin"))

    @admin_app.get("/admin")
    async def admin_only(req):
        return {"ok": True}

    billing_app = HasAPI()
    billing_app.use(inject_user)
    billing_app.use(require_permission("billing:read", "billing:write"))

    @billing_app.get("/billing")
    async def billing(req):
        return {"billing": "ok"}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=admin_app), base_url="http://testserver") as client:
        # Unauthenticated -> 401
        r_unauth = await client.get("/admin")
        assert r_unauth.status_code == 401

        # Wrong role -> 403
        r_forbid = await client.get("/admin", headers={"x-test-roles": "viewer"})
        assert r_forbid.status_code == 403

        # Correct role -> 200
        r_ok = await client.get("/admin", headers={"x-test-roles": "editor,admin"})
        assert r_ok.status_code == 200

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=billing_app), base_url="http://testserver") as client:
        # Partial permissions -> 403
        r_perm_fail = await client.get("/billing", headers={"x-test-perms": "billing:read"})
        assert r_perm_fail.status_code == 403

        # Full permissions -> 200
        r_perm_ok = await client.get("/billing", headers={"x-test-perms": "billing:read,billing:write"})
        assert r_perm_ok.status_code == 200


async def test_refresh_token_rotation_and_reuse_detection():
    mgr = RefreshTokenManager(store=MemoryStore())
    t1 = await mgr.issue("user-42", meta={"device": "ios"})
    assert t1.generation == 1

    t2 = await mgr.rotate(t1.token)
    assert t2.generation == 2
    assert t2.family_id == t1.family_id
    assert t2.token != t1.token

    # Replay of t1 triggers reuse detection and revokes the entire family!
    with pytest.raises(TokenReuseError):
        await mgr.rotate(t1.token)

    # Even the legitimate t2 is now revoked because the family was compromised
    with pytest.raises(TokenReuseError):
        await mgr.rotate(t2.token)


# ---------------------------------------------------------------------------
# 3. Unified Object Storage
# ---------------------------------------------------------------------------


async def test_local_storage_and_traversal_guard(tmp_path: Path):
    storage = LocalStorage(tmp_path / "uploads", base_url="https://cdn.test/files", secret="s3cr3t")
    meta = await storage.put("avatars/u1.txt", b"hello-kilat", content_type="text/plain", metadata={"owner": "u1"})
    assert meta.size == 11
    assert await storage.get("avatars/u1.txt") == b"hello-kilat"

    head = await storage.head("avatars/u1.txt")
    assert head is not None and head.metadata == {"owner": "u1"}

    url = await storage.presign_url("avatars/u1.txt", expires_in=120)
    qs = parse_qs(urlparse(url).query)
    assert storage.verify_presigned("avatars/u1.txt", int(qs["expires"][0]), qs["sig"][0]) is True

    assert await storage.delete("avatars/u1.txt") is True
    assert await storage.get("avatars/u1.txt") is None
    assert await storage.delete("avatars/u1.txt") is False

    with pytest.raises(ValueError, match="path traversal"):
        await storage.get("../../etc/passwd")


async def test_s3_storage_sigv4_signing_and_presign():
    s3 = S3Storage(
        bucket="kilat-assets",
        access_key="AKIAEXAMPLE",
        secret_key="secretkeyexample",
        region="us-east-1",
        endpoint_url="https://r2.example.com",
    )
    fixed_now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
    hdrs = s3.sign_headers("PUT", "https://r2.example.com/kilat-assets/hello.txt", payload=b"abc", now=fixed_now)
    assert hdrs["x-amz-date"] == "20261216T120000Z"
    assert hdrs["authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKIAEXAMPLE/20261216/us-east-1/s3/aws4_request")

    presigned = await s3.presign_url("docs/report.pdf", expires_in=900, now=fixed_now)
    parsed = urlparse(presigned)
    qs = parse_qs(parsed.query)
    assert parsed.path == "/kilat-assets/docs/report.pdf"
    assert qs["X-Amz-Algorithm"] == ["AWS4-HMAC-SHA256"]
    assert qs["X-Amz-Expires"] == ["900"]
    assert len(qs["X-Amz-Signature"][0]) == 64


# ---------------------------------------------------------------------------
# 4. WebSocket RoomHub
# ---------------------------------------------------------------------------


async def test_room_hub_broadcast_and_presence():
    hub = RoomHub()
    inbox_a: list = []
    inbox_b: list = []

    async def send_a(msg):
        inbox_a.append(msg)

    async def send_b(msg):
        inbox_b.append(msg)

    await hub.join("chat:1", "c1", meta={"name": "Alice"}, send_fn=send_a)
    await hub.join("chat:1", "c2", meta={"name": "Bob"}, send_fn=send_b)

    pres = await hub.presence("chat:1")
    assert {p["client_id"] for p in pres} == {"c1", "c2"}

    delivered = await hub.broadcast("chat:1", {"text": "hi"}, except_client_id="c1")
    assert delivered == 1
    assert inbox_a == []
    assert inbox_b == [{"text": "hi"}]

    assert await hub.leave("chat:1", "c1") is True
    assert await hub.count("chat:1") == 1
    assert await hub.leave_all("c2") == ["chat:1"]
    assert await hub.rooms() == []


# ---------------------------------------------------------------------------
# 5. Security Hardening & Malformed-Packet Fuzz-Style Tests
# ---------------------------------------------------------------------------


def test_malformed_cbor_fuzz():
    bad_inputs = [
        b"",
        b"\xff",  # unexpected break
        b"\x45abc",  # truncated byte string
        b"\x63\xff\xfe\xfd",  # invalid UTF-8 text string
        b"\x9b\xff\xff\xff\xff\xff\xff\xff\xff",  # huge array length
        b"\xbb\xff\xff\xff\xff\xff\xff\xff\xff",  # huge map length
        b"\xa1\x81\x01\x02",  # unhashable array key in map
        b"\x81" * 100 + b"\x01",  # excessive nesting depth
        b"\x01\x02",  # trailing bytes
    ]
    for raw in bad_inputs:
        with pytest.raises(CborError):
            cbor_decode(raw)

    rng = random.Random(42)
    for _ in range(150):
        fuzz = bytes(rng.getrandbits(8) for _ in range(rng.randint(0, 32)))
        try:
            cbor_decode(fuzz)
        except CborError:
            pass


def test_malformed_coap_fuzz():
    bad_inputs = [
        b"",
        b"\x40\x01",  # < 4 bytes
        b"\x80\x01\x00\x01",  # version 2 (unsupported)
        b"\x49\x01\x00\x01" + b"\x00" * 9,  # tkl=9 (>8)
        b"\x44\x01\x00\x01\xaa",  # truncated token
        b"\x40\x01\x00\x01\xff",  # payload marker with empty payload
        b"\x40\x01\x00\x01\x15abc",  # truncated option value
    ]
    for raw in bad_inputs:
        with pytest.raises(CoapProtocolError):
            decode_coap_packet(raw)

    rng = random.Random(43)
    for _ in range(150):
        fuzz = bytes(rng.getrandbits(8) for _ in range(rng.randint(0, 32)))
        try:
            decode_coap_packet(fuzz)
        except CoapProtocolError:
            pass


def test_malformed_mqtt_fuzz():
    bad_inputs = [
        b"",
        b"\x10",  # truncated
        b"\x10\xff\xff\xff\xff\x00",  # malformed varint (>4 continuation bytes)
        b"\xf0\x00",  # unsupported packet type 15
        b"\x30\x0a\x00\x05abc",  # truncated PUBLISH body
        b"\x10\x04\x00\x04MQTT",  # truncated CONNECT
    ]
    for raw in bad_inputs:
        with pytest.raises(MqttProtocolError):
            decode_packet(raw)

    rng = random.Random(44)
    for _ in range(150):
        fuzz = bytes(rng.getrandbits(8) for _ in range(rng.randint(0, 32)))
        try:
            decode_packet(fuzz)
        except MqttProtocolError:
            pass


async def test_malformed_ws_frame_fuzz():
    async def feed(raw: bytes, max_size: int = 1024):
        reader = asyncio.StreamReader()
        reader.feed_data(raw)
        reader.feed_eof()
        return await read_ws_frame(reader, max_size=max_size)

    # Truncated header
    with pytest.raises(asyncio.IncompleteReadError):
        await feed(b"\x81")

    # Reserved opcode 0x3
    with pytest.raises(ValueError, match="Reserved WebSocket opcode"):
        await feed(b"\x83\x00")

    # Oversized 64-bit length frame rejected before reading body
    oversized = bytes([0x82, 127]) + struct.pack("!Q", 10_000_000)
    with pytest.raises(ValueError, match="exceeds max_size"):
        await feed(oversized, max_size=4096)

    # Truncated masked payload
    with pytest.raises(asyncio.IncompleteReadError):
        await feed(b"\x81\x85\x11\x22\x33\x44ab")
