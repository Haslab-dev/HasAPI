"""
KilatPy / HasAPI Fast Response - orjson-only, RSGI + ASGI compatible.
"""

from __future__ import annotations
import orjson
from typing import Dict, Any, Optional, List, Tuple, AsyncIterable

_JSON_CONTENT_TYPE = b"application/json"
_HTML_CONTENT_TYPE = b"text/html; charset=utf-8"
_TEXT_CONTENT_TYPE = b"text/plain; charset=utf-8"
_SSE_CONTENT_TYPE = b"text/event-stream; charset=utf-8"
_JSON_HEADERS = [(b"content-type", _JSON_CONTENT_TYPE)]


def fast_json_response(
    data: Any,
    status: int = 200,
    headers: Optional[Dict[str, str]] = None,
) -> tuple:
    body = orjson.dumps(data, option=orjson.OPT_SERIALIZE_NUMPY | orjson.OPT_NON_STR_KEYS)
    if headers:
        headers_list = [(k.encode(), v.encode()) for k, v in headers.items()]
        headers_list.append((b"content-type", _JSON_CONTENT_TYPE))
    else:
        headers_list = _JSON_HEADERS.copy()
    headers_list.append((b"content-length", str(len(body)).encode()))
    return status, headers_list, body


class FastResponse:
    """Fast response object supporting both ASGI and Granian RSGI."""

    __slots__ = ("status", "headers", "body", "content_type")

    def __init__(
        self,
        body: bytes = b"",
        status: int = 200,
        headers: Optional[Dict[str, str]] = None,
        content_type: str = "application/json",
    ):
        self.status = status
        self.body = body
        self.content_type = content_type
        self.headers = dict(headers) if headers else {}

    def rsgi_headers(self) -> List[Tuple[str, str]]:
        has_ct = any(k.lower() == "content-type" for k in self.headers)
        out = [(k, v) for k, v in self.headers.items()]
        if not has_ct:
            out.append(("content-type", self.content_type))
        return out

    def send_rsgi(self, proto: Any) -> None:
        proto.response_bytes(
            status=self.status,
            headers=self.rsgi_headers(),
            body=self.body,
        )

    async def __call__(self, scope: dict, receive: callable, send: callable):
        has_ct = False
        headers_list = []
        for k, v in self.headers.items():
            kl = k.lower()
            if kl == "content-type":
                has_ct = True
            headers_list.append((kl.encode("latin-1"), v.encode("latin-1")))
        if not has_ct:
            headers_list.append((b"content-type", self.content_type.encode("latin-1")))
        headers_list.append((b"content-length", str(len(self.body)).encode("latin-1")))

        await send(
            {
                "type": "http.response.start",
                "status": self.status,
                "headers": headers_list,
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": self.body,
            }
        )


class FastJSONResponse(FastResponse):
    """JSON response using native Rust orjson."""

    def __init__(
        self,
        data: Any,
        status: int = 200,
        headers: Optional[Dict[str, str]] = None,
    ):
        body = orjson.dumps(data, option=orjson.OPT_SERIALIZE_NUMPY | orjson.OPT_NON_STR_KEYS)
        super().__init__(body, status, headers, "application/json")


class FastHTMLResponse(FastResponse):
    def __init__(
        self,
        content: str,
        status: int = 200,
        headers: Optional[Dict[str, str]] = None,
    ):
        super().__init__(content.encode("utf-8"), status, headers, "text/html; charset=utf-8")


class FastTextResponse(FastResponse):
    def __init__(
        self,
        content: str,
        status: int = 200,
        headers: Optional[Dict[str, str]] = None,
    ):
        super().__init__(content.encode("utf-8"), status, headers, "text/plain; charset=utf-8")


class FastRedirectResponse(FastResponse):
    def __init__(
        self,
        url: str,
        status: int = 302,
        headers: Optional[Dict[str, str]] = None,
    ):
        hdrs = dict(headers) if headers else {}
        hdrs["location"] = url
        super().__init__(b"", status, hdrs, "text/plain; charset=utf-8")


class FastProblemResponse(FastResponse):
    """RFC 7807 / RFC 9457 Problem Details response (`application/problem+json`)."""

    def __init__(
        self,
        status: int,
        title: str = "Error",
        detail: Optional[str] = None,
        type_uri: Optional[str] = None,
        instance: Optional[str] = None,
        extensions: Optional[Dict[str, Any]] = None,
    ):
        payload: Dict[str, Any] = {
            "type": type_uri or f"https://httpstatuses.com/{status}",
            "title": title,
            "status": status,
        }
        if detail:
            payload["detail"] = detail
        if instance:
            payload["instance"] = instance
        if extensions:
            payload["extensions"] = extensions
        body = orjson.dumps(payload)
        super().__init__(body, status, None, "application/problem+json")


class FastStreamingResponse:
    """Streaming response for async generators (ASGI + RSGI)."""

    __slots__ = ("content", "status", "headers", "content_type")

    def __init__(
        self,
        content: AsyncIterable,
        status: int = 200,
        headers: Optional[Dict[str, str]] = None,
        content_type: str = "text/plain; charset=utf-8",
    ):
        self.content = content
        self.status = status
        self.headers = dict(headers) if headers else {}
        self.content_type = content_type

    async def send_rsgi(self, proto: Any) -> None:
        hdrs = [(k, v) for k, v in self.headers.items()]
        hdrs.append(("content-type", self.content_type))
        trx = proto.response_stream(status=self.status, headers=hdrs)
        async for chunk in self.content:
            if isinstance(chunk, str):
                await trx.send_str(chunk)
            else:
                await trx.send_bytes(chunk)

    async def __call__(self, scope: dict, receive: callable, send: callable):
        headers_list = [
            (k.lower().encode("latin-1"), v.encode("latin-1"))
            for k, v in self.headers.items()
        ]
        headers_list.append((b"content-type", self.content_type.encode("latin-1")))

        await send(
            {
                "type": "http.response.start",
                "status": self.status,
                "headers": headers_list,
            }
        )
        async for chunk in self.content:
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8")
            await send(
                {
                    "type": "http.response.body",
                    "body": chunk,
                    "more_body": True,
                }
            )
        await send({"type": "http.response.body", "body": b""})


class FastSSEResponse(FastStreamingResponse):
    """Server-Sent Events streaming response."""

    def __init__(
        self,
        content: AsyncIterable,
        status: int = 200,
        headers: Optional[Dict[str, str]] = None,
    ):
        hdrs = dict(headers) if headers else {}
        hdrs["cache-control"] = "no-cache"
        hdrs["connection"] = "keep-alive"
        super().__init__(content, status, hdrs, "text/event-stream; charset=utf-8")
