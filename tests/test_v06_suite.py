"""
Comprehensive test suite for KilatPy v0.6.0:
- Laravel-style Web Routing (named routes, fluent constraints, optional params,
  signed URLs, resource/api_resource, domain routing, method_override,
  redirect, view, route inspection, bind_model)
- KilatView Templating Engine (lexer/parser/AST, XSS escaping, dot-path, ?? fallback,
  raw echo, @if/@elseif/@else/@endif, @for/@empty/@endfor, @extends/@section/@yield,
  @include, comments, helpers, path traversal guard, circular extends, unclosed tags,
  AST cache & reload=True mtime invalidation)
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Optional

import httpx
import pytest

from hasapi import (
    FastHTMLResponse,
    FastRequest,
    KilatDB,
    KilatPy,
    KilatView,
    TemplateError,
    TemplateNotFoundError,
    TemplateSyntaxError,
    ViewEngine,
    bind_model,
    method_override,
    signed,
)


# ---------------------------------------------------------------------------
# Part 1: Laravel-Style Web Routing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_named_routes_and_url_generation():
    app = KilatPy(docs=False)

    @app.get("/users/{id}", name="users.show")
    async def show_user(request: FastRequest, id: str):
        return {"id": id}

    @app.get("/posts/{slug}").name("posts.show")
    async def show_post(request: FastRequest, slug: str):
        return {"slug": slug}

    @app.get("/archive/{year?}/{month?}").name("archive.index")
    async def archive(request: FastRequest, year: Optional[str] = None, month: Optional[str] = None):
        return {"year": year, "month": month}

    assert app.url("users.show", {"id": 42}) == "/users/42"
    assert app.url("users.show", {"id": 42, "tab": "profile"}) == "/users/42?tab=profile"
    assert app.url("posts.show", {"slug": "hello-world"}) == "/posts/hello-world"
    assert app.url("archive.index") == "/archive"
    assert app.url("archive.index", {"year": 2026}) == "/archive/2026"
    assert app.url("archive.index", {"year": 2026, "month": "12"}) == "/archive/2026/12"

    with pytest.raises(KeyError):
        app.url("nonexistent.route")

    with pytest.raises(ValueError):
        app.url("users.show")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        r1 = await client.get("/archive")
        assert r1.status_code == 200
        assert r1.json() == {"year": None, "month": None}

        r2 = await client.get("/archive/2026")
        assert r2.status_code == 200
        assert r2.json() == {"year": "2026", "month": None}

        r3 = await client.get("/archive/2026/12")
        assert r3.status_code == 200
        assert r3.json() == {"year": "2026", "month": "12"}


@pytest.mark.asyncio
async def test_route_constraints_and_404_on_mismatch():
    app = KilatPy(docs=False)

    @app.get("/num/{id}").where_number("id")
    async def by_num(id: str):
        return {"id": id}

    @app.get("/alpha/{code}").where_alpha("code")
    async def by_alpha(code: str):
        return {"code": code}

    @app.get("/uuid/{uid}").where_uuid("uid")
    async def by_uuid(uid: str):
        return {"uid": uid}

    @app.get("/status/{state}").where_in("state", ["open", "closed"])
    async def by_state(state: str):
        return {"state": state}

    @app.get("/custom/{slug}/{ver}").where({"slug": r"[a-z-]+", "ver": r"v\d+"})
    async def by_custom(slug: str, ver: str):
        return {"slug": slug, "ver": ver}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/num/123")).status_code == 200
        assert (await client.get("/num/abc")).status_code == 404
        assert (await client.get("/num/²")).status_code == 404  # non-ASCII digit rejected

        assert (await client.get("/alpha/kilat")).status_code == 200
        assert (await client.get("/alpha/kilat1")).status_code == 404

        valid_uuid = "550e8400-e29b-41d4-a716-446655440000"
        assert (await client.get(f"/uuid/{valid_uuid}")).status_code == 200
        assert (await client.get("/uuid/not-a-uuid")).status_code == 404
        assert (await client.get("/uuid/550e8400-e29b-41d4-a716-44665544000z")).status_code == 404

        assert (await client.get("/status/open")).status_code == 200
        assert (await client.get("/status/pending")).status_code == 404

        assert (await client.get("/custom/my-app/v2")).status_code == 200
        assert (await client.get("/custom/MY_APP/v2")).status_code == 404
        assert (await client.get("/custom/my-app/2")).status_code == 404


@pytest.mark.asyncio
async def test_signed_url_and_middleware():
    secret = "super-secret-key"
    app = KilatPy(docs=False)
    app.use(signed(secret))

    @app.get("/invitations/{id}", name="invite.accept")
    async def accept_invite(id: str):
        return {"accepted": id}

    valid_url = app.signed_url("invite.accept", {"id": "99"}, expires_in=600, secret=secret)
    expired_url = app.signed_url("invite.accept", {"id": "99"}, expires_in=-10, secret=secret)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        r_ok = await client.get(valid_url)
        assert r_ok.status_code == 200
        assert r_ok.json() == {"accepted": "99"}

        # Missing signature -> 403 RFC 7807
        r_missing = await client.get("/invitations/99")
        assert r_missing.status_code == 403
        assert r_missing.headers["content-type"] == "application/problem+json"

        # Tampered parameter -> 403
        tampered = valid_url.replace("/invitations/99?", "/invitations/100?")
        r_tampered = await client.get(tampered)
        assert r_tampered.status_code == 403

        # Tampered signature -> 403
        bad_sig = valid_url[:-1] + ("0" if valid_url[-1] != "0" else "1")
        r_bad_sig = await client.get(bad_sig)
        assert r_bad_sig.status_code == 403

        # Expired -> 403
        r_exp = await client.get(expired_url)
        assert r_exp.status_code == 403


@pytest.mark.asyncio
async def test_resource_and_api_resource_routing():
    class PostController:
        async def index(self):
            return {"action": "index"}

        async def create(self):
            return {"action": "create"}

        async def store(self):
            return {"action": "store"}

        async def show(self, id: str):
            return {"action": "show", "id": id}

        async def edit(self, id: str):
            return {"action": "edit", "id": id}

        async def update(self, id: str):
            return {"action": "update", "id": id}

        async def destroy(self, id: str):
            return {"action": "destroy", "id": id}

    app = KilatPy(docs=False)
    app.resource("/posts", PostController)
    app.api_resource("/api/items", PostController, name="items")

    assert app.url("posts.index") == "/posts"
    assert app.url("posts.create") == "/posts/create"
    assert app.url("posts.show", {"id": 5}) == "/posts/5"
    assert app.url("posts.edit", {"id": 5}) == "/posts/5/edit"
    assert app.url("items.show", {"id": 7}) == "/api/items/7"
    with pytest.raises(KeyError):
        app.url("items.create")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/posts")).json() == {"action": "index"}
        assert (await client.get("/posts/create")).json() == {"action": "create"}
        assert (await client.post("/posts")).json() == {"action": "store"}
        assert (await client.get("/posts/5")).json() == {"action": "show", "id": "5"}
        assert (await client.get("/posts/5/edit")).json() == {"action": "edit", "id": "5"}
        assert (await client.put("/posts/5")).json() == {"action": "update", "id": "5"}
        assert (await client.patch("/posts/5")).json() == {"action": "update", "id": "5"}
        assert (await client.delete("/posts/5")).json() == {"action": "destroy", "id": "5"}


@pytest.mark.asyncio
async def test_domain_routing_method_override_redirect_and_routes_inspection():
    app = KilatPy(docs=False)
    app.use(method_override())

    tenant = app.domain("{tenant}.example.com")

    @tenant.get("/dashboard", name="tenant.dashboard")
    async def tenant_dashboard(request: FastRequest):
        return {
            "tenant": request.domain_params["tenant"],
            "from_path": request.path_params["tenant"],
        }

    @app.put("/items/{id}", name="items.update")
    async def update_item(id: str):
        return {"method": "PUT", "id": id}

    @app.patch("/items/{id}")
    async def patch_item(id: str):
        return {"method": "PATCH", "id": id}

    @app.delete("/items/{id}")
    async def delete_item(id: str):
        return {"method": "DELETE", "id": id}

    app.redirect("/old-home", "/new-home", status=301).name("legacy.home")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        r_dom = await client.get("/dashboard", headers={"Host": "acme.example.com:8000"})
        assert r_dom.status_code == 200
        assert r_dom.json() == {"tenant": "acme", "from_path": "acme"}

        r_dom_miss = await client.get("/dashboard", headers={"Host": "other.org"})
        assert r_dom_miss.status_code == 404

        # Method override via form _method
        r_put = await client.post("/items/10", data={"_method": "PUT"})
        assert r_put.status_code == 200
        assert r_put.json() == {"method": "PUT", "id": "10"}

        r_del = await client.post("/items/10", data={"_method": "DELETE"})
        assert r_del.status_code == 200
        assert r_del.json() == {"method": "DELETE", "id": "10"}

        # Method override via X-HTTP-Method-Override header
        r_patch = await client.post("/items/10", headers={"X-HTTP-Method-Override": "PATCH"})
        assert r_patch.status_code == 200
        assert r_patch.json() == {"method": "PATCH", "id": "10"}

        # Redirect
        r_redir = await client.get("/old-home", follow_redirects=False)
        assert r_redir.status_code == 301
        assert r_redir.headers["location"] == "/new-home"

    inspected = app.routes()
    names = {r["name"] for r in inspected if r["name"]}
    assert {"tenant.dashboard", "items.update", "legacy.home"}.issubset(names)
    dom_entry = next(r for r in inspected if r["name"] == "tenant.dashboard")
    assert dom_entry["domain"] == "{tenant}.example.com"
    assert dom_entry["method"] == "GET"


@pytest.mark.asyncio
async def test_bind_model_middleware(tmp_path: Path):
    db = KilatDB(str(tmp_path / "test.db"))
    await db.connect()
    await db.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
    await db.execute("INSERT INTO users (id, name) VALUES (1, 'Alice')")

    app = KilatPy(docs=False)
    app.use(bind_model(db, "users", "user_id"))

    @app.get("/users/{user_id}")
    async def get_user(request: FastRequest, user_id: str):
        return {"user": request.state["user_id"]}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        r_ok = await client.get("/users/1")
        assert r_ok.status_code == 200
        assert r_ok.json() == {"user": {"id": 1, "name": "Alice"}}

        r_miss = await client.get("/users/999")
        assert r_miss.status_code == 404
        assert r_miss.headers["content-type"] == "application/problem+json"

    await db.close()


# ---------------------------------------------------------------------------
# Part 2: KilatView Templating Engine
# ---------------------------------------------------------------------------


def test_kilatview_syntax_xss_control_flow_and_layouts():
    templates = {
        "layouts/app": (
            "<!doctype html><html><head><title>@yield('title', 'Default')</title></head>"
            "<body>@include('partials/nav')<main>@yield('content')</main></body></html>"
        ),
        "partials/nav": "<nav>{{ app_name ?? 'Kilat' }}</nav>",
        "pages/home": (
            "@extends('layouts/app')"
            "@section('title')Home@endsection"
            "@section('content')"
            "{{-- Secret comment --}}"
            "<h1>{{ user.name ?? 'Guest' }}</h1>"
            "<div>{!! raw_html !!}</div>"
            "@if(user.admin && count >= 1)"
            "<span>Admin</span>"
            "@elseif(count == 0 || !user.admin)"
            "<span>Member</span>"
            "@else"
            "<span>Other</span>"
            "@endif"
            "<ul>"
            "@for(item in items)"
            "<li data-i='{{ loop.index }}' data-first='{{ loop.first }}' data-last='{{ loop.last }}'>{{ item }}</li>"
            "@empty"
            "<li>Empty</li>"
            "@endfor"
            "</ul>"
            "@endsection"
        ),
        "pages/empty": (
            "@for(x in items){{ x }}@empty<span>No items</span>@endfor"
        ),
    }

    view = KilatView.from_map(templates)

    out = view.render(
        "pages/home",
        {
            "user": {"name": '<script>alert("xss\'&")</script>', "admin": True},
            "raw_html": "<b>Bold</b>",
            "count": 2,
            "items": ["a", "b"],
        },
    )

    assert "Secret comment" not in out
    assert "<nav>Kilat</nav>" in out
    assert "<title>Home</title>" in out
    # Auto-XSS escaping of &, <, >, ", '
    assert "&lt;script&gt;alert(&quot;xss&#x27;&amp;&quot;)&lt;/script&gt;" in out
    # Raw echo
    assert "<div><b>Bold</b></div>" in out
    # Control flow
    assert "<span>Admin</span>" in out
    # Loop metadata
    assert "<li data-i='0' data-first='True' data-last='False'>a</li>" in out
    assert "<li data-i='1' data-first='False' data-last='True'>b</li>" in out

    # Fallback ?? when user is missing
    out_guest = view.render("pages/home", {"user": {}, "raw_html": "", "count": 0, "items": []})
    assert "<h1>Guest</h1>" in out_guest
    assert "<span>Member</span>" in out_guest
    assert "<li>Empty</li>" in out_guest

    assert view.render("pages/empty", {"items": []}) == "<span>No items</span>"


@pytest.mark.asyncio
async def test_app_render_request_render_view_route_and_helpers():
    templates = {
        "hello": (
            "<form method='POST' action='{{ route(\"users.update\", id=42) }}'>"
            "{{ csrf_field() }}"
            "{{ method_field('PUT') }}"
            "<a href='{{ signed_route(\"users.update\", id=42) }}'>Signed</a>"
            "</form>"
        ),
        "static_page": "<h1>{{ title }}</h1>",
    }
    app = KilatPy(docs=False)
    app.set_signing_secret("my-app-secret")
    app.set_view_engine(KilatView.from_map(templates))

    @app.put("/users/{id}", name="users.update")
    async def update_user(id: str):
        return {"id": id}

    @app.get("/greet")
    async def greet(request: FastRequest):
        return request.render("hello", {"csrf_token": "tok123"})

    app.view("/about", "static_page", {"title": "About KilatPy"}).name("about")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        r1 = await client.get("/greet")
        assert r1.status_code == 200
        assert r1.headers["content-type"] == "text/html; charset=utf-8"
        body = r1.text
        assert "action='/users/42'" in body
        assert '<input type="hidden" name="_token" value="tok123">' in body
        assert '<input type="hidden" name="_method" value="PUT">' in body
        assert "signature=" in body

        r2 = await client.get("/about")
        assert r2.status_code == 200
        assert r2.text == "<h1>About KilatPy</h1>"

        # Custom ViewEngine ABC subclass
        class UpperEngine(ViewEngine):
            def render(self, name: str, data=None) -> str:
                return f"CUSTOM:{name}"

        app.set_view_engine(UpperEngine())
        res = app.render("demo")
        assert isinstance(res, FastHTMLResponse)
        assert res.body == b"CUSTOM:demo"


def test_kilatview_security_errors_and_reload_cache(tmp_path: Path):
    tpl_dir = tmp_path / "views"
    tpl_dir.mkdir()
    page = tpl_dir / "index.html"
    page.write_text("v1: {{ msg }}", encoding="utf-8")

    # Production cache (reload=False)
    prod_view = KilatView(tpl_dir, reload=False)
    assert prod_view.render("index", {"msg": "ok"}) == "v1: ok"
    page.write_text("v2: {{ msg }}", encoding="utf-8")
    assert prod_view.render("index", {"msg": "ok"}) == "v1: ok"

    # Dev reload (reload=True) with mtime bump
    dev_view = KilatView(tpl_dir, reload=True)
    assert dev_view.render("index", {"msg": "ok"}) == "v2: ok"
    page.write_text("v3: {{ msg }}", encoding="utf-8")
    stat = page.stat()
    os.utime(page, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    assert dev_view.render("index", {"msg": "ok"}) == "v3: ok"

    # Path traversal guard
    with pytest.raises(TemplateError):
        prod_view.render("../secret")
    with pytest.raises(TemplateError):
        prod_view.render("/etc/passwd")
    with pytest.raises(TemplateNotFoundError):
        prod_view.render("does_not_exist")

    # Circular @extends detection
    circ = KilatView.from_map(
        {
            "a": "@extends('b')@section('x')A@endsection",
            "b": "@extends('a')@yield('x')",
        }
    )
    with pytest.raises(TemplateError, match="Circular @extends"):
        circ.render("a")

    # Unclosed tags compile errors
    for bad_tpl in (
        "{{ unclosed",
        "{!! unclosed",
        "{{-- unclosed",
        "@if(true) hello",
        "@for(x in items) {{ x }}",
        "@section('main') body",
        "@endif",
    ):
        bad_view = KilatView.from_map({"bad": bad_tpl})
        with pytest.raises(TemplateSyntaxError):
            bad_view.render("bad")
