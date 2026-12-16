"""Tests for KilatPy built-in OpenAPI /docs endpoints."""

import json
from unittest.mock import AsyncMock

import pytest

from hasapi import HasAPI, JSONResponse
from hasapi.openapi import api_doc, request_body, response


async def _call(app, path, method="GET"):
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 8000),
    }
    receive = AsyncMock(return_value={"type": "http.request.body", "body": b""})
    send = AsyncMock()
    await app(scope, receive, send)
    start = send.call_args_list[0].args[0]
    body = send.call_args_list[1].args[0]
    return start, body


@pytest.mark.asyncio
async def test_openapi_json_and_swagger_ui():
    app = HasAPI(title="Docs API", version="9.9.9", description="Demo API")

    @app.get("/items/{item_id}")
    async def get_item(item_id: str):
        return JSONResponse({"item_id": item_id})

    start, body = await _call(app, "/openapi.json")
    assert start["status"] == 200
    spec = json.loads(body["body"])
    assert spec["openapi"] == "3.0.0"
    assert spec["info"] == {
        "title": "Docs API",
        "version": "9.9.9",
        "description": "Demo API",
    }
    op = spec["paths"]["/items/{item_id}"]["get"]
    assert op["summary"] == "get_item"
    assert op["parameters"][0]["name"] == "item_id"
    assert "/openapi.json" not in spec["paths"]
    assert "/docs" not in spec["paths"]

    start, body = await _call(app, "/docs")
    assert start["status"] == 200
    html = body["body"].decode()
    assert "swagger-ui" in html
    assert "/openapi.json" in html


@pytest.mark.asyncio
async def test_openapi_reads_api_doc_metadata():
    app = HasAPI(title="Meta API", version="1.0.0")

    @app.post("/items")
    @api_doc(
        summary="Create an item",
        description="Creates a new item",
        tags=["items"],
        security=[{"bearerAuth": []}],
    )
    @request_body(
        {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        }
    )
    @response(201, {"type": "object", "properties": {"id": {"type": "string"}}}, "Created")
    async def create_item():
        return JSONResponse({"id": "1"}, status_code=201)

    _, body = await _call(app, "/openapi.json")
    spec = json.loads(body["body"])
    op = spec["paths"]["/items"]["post"]
    assert op["summary"] == "Create an item"
    assert op["description"] == "Creates a new item"
    assert op["tags"] == ["items"]
    assert op["security"] == [{"bearerAuth": []}]
    assert op["requestBody"]["content"]["application/json"]["schema"]["required"] == ["name"]
    assert "201" in op["responses"]
