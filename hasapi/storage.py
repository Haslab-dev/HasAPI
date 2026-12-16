"""
KilatPy Unified Object Storage:
- ObjectStorage ABC (`put`, `get`, `delete`, `head`, `presign_url`)
- LocalStorage (filesystem-backed with path-traversal protection & HMAC presigning)
- S3Storage (pure Python stdlib AWS SigV4 canonical signing & presigned URLs for S3/R2/MinIO)
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Union
from urllib.parse import quote, urlencode, urlparse

import httpx


@dataclass
class ObjectMeta:
    """Metadata describing a stored object."""

    key: str
    size: int
    content_type: str = "application/octet-stream"
    etag: str = ""
    last_modified: Optional[float] = None
    metadata: Dict[str, str] = field(default_factory=dict)


class ObjectStorage(ABC):
    """Abstract async object storage interface."""

    @abstractmethod
    async def put(
        self,
        key: str,
        data: bytes,
        content_type: str = "application/octet-stream",
        metadata: Optional[Dict[str, str]] = None,
    ) -> ObjectMeta:
        """Store `data` under `key`."""

    @abstractmethod
    async def get(self, key: str) -> Optional[bytes]:
        """Fetch object bytes for `key`, or `None` if missing."""

    @abstractmethod
    async def delete(self, key: str) -> bool:
        """Delete `key`. Return `True` if removed, `False` if missing."""

    @abstractmethod
    async def head(self, key: str) -> Optional[ObjectMeta]:
        """Return `ObjectMeta` for `key`, or `None` if missing."""

    @abstractmethod
    async def presign_url(
        self,
        key: str,
        expires_in: int = 3600,
        method: str = "GET",
    ) -> str:
        """Generate a presigned URL for `key`."""


class LocalStorage(ObjectStorage):
    """
    Filesystem-backed `ObjectStorage` with path-traversal protection.
    """

    def __init__(
        self,
        root: Union[str, Path],
        base_url: str = "/files",
        secret: Optional[str] = None,
    ) -> None:
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.base_url = base_url.rstrip("/")
        self.secret = secret

    def _resolve(self, key: str) -> Path:
        clean = key.lstrip("/")
        if not clean:
            raise ValueError("Storage key cannot be empty")
        target = (self.root / clean).resolve()
        if not target.is_relative_to(self.root):
            raise ValueError(f"Invalid storage key (path traversal): {key!r}")
        return target

    def _meta_path(self, target: Path) -> Path:
        return target.with_name(target.name + ".kilatmeta.json")

    async def put(
        self,
        key: str,
        data: bytes,
        content_type: str = "application/octet-stream",
        metadata: Optional[Dict[str, str]] = None,
    ) -> ObjectMeta:
        target = self._resolve(key)
        etag = hashlib.sha256(data).hexdigest()[:32]
        meta_dict = {
            "content_type": content_type,
            "etag": etag,
            "metadata": dict(metadata) if metadata else {},
        }

        def _write() -> float:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            self._meta_path(target).write_text(json.dumps(meta_dict), encoding="utf-8")
            return target.stat().st_mtime

        mtime = await asyncio.to_thread(_write)
        return ObjectMeta(
            key=key,
            size=len(data),
            content_type=content_type,
            etag=etag,
            last_modified=mtime,
            metadata=meta_dict["metadata"],
        )

    async def get(self, key: str) -> Optional[bytes]:
        target = self._resolve(key)

        def _read() -> Optional[bytes]:
            if not target.is_file():
                return None
            return target.read_bytes()

        return await asyncio.to_thread(_read)

    async def delete(self, key: str) -> bool:
        target = self._resolve(key)

        def _unlink() -> bool:
            if not target.is_file():
                return False
            target.unlink()
            mp = self._meta_path(target)
            if mp.is_file():
                mp.unlink()
            return True

        return await asyncio.to_thread(_unlink)

    async def head(self, key: str) -> Optional[ObjectMeta]:
        target = self._resolve(key)

        def _stat() -> Optional[ObjectMeta]:
            if not target.is_file():
                return None
            st = target.stat()
            mp = self._meta_path(target)
            content_type = "application/octet-stream"
            etag = ""
            metadata: Dict[str, str] = {}
            if mp.is_file():
                info = json.loads(mp.read_text(encoding="utf-8"))
                content_type = info.get("content_type", content_type)
                etag = info.get("etag", "")
                metadata = info.get("metadata", {})
            return ObjectMeta(
                key=key,
                size=st.st_size,
                content_type=content_type,
                etag=etag,
                last_modified=st.st_mtime,
                metadata=metadata,
            )

        return await asyncio.to_thread(_stat)

    async def presign_url(
        self,
        key: str,
        expires_in: int = 3600,
        method: str = "GET",
    ) -> str:
        self._resolve(key)
        encoded_key = quote(key.lstrip("/"), safe="/")
        url = f"{self.base_url}/{encoded_key}"
        if not self.secret:
            return url
        expires = int(time.time()) + int(expires_in)
        sig = self._sign(key.lstrip("/"), expires, method.upper())
        return f"{url}?{urlencode({'expires': expires, 'method': method.upper(), 'sig': sig})}"

    def _sign(self, key: str, expires: int, method: str) -> str:
        msg = f"{method}:{key}:{expires}".encode("utf-8")
        return hmac.new(self.secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()

    def verify_presigned(self, key: str, expires: int, sig: str, method: str = "GET") -> bool:
        if not self.secret or time.time() > expires:
            return False
        expected = self._sign(key.lstrip("/"), expires, method.upper())
        return hmac.compare_digest(expected, sig)


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _sigv4_signing_key(secret_key: str, date_stamp: str, region: str, service: str = "s3") -> bytes:
    k_date = _hmac_sha256(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, service)
    return _hmac_sha256(k_service, "aws4_request")


class S3Storage(ObjectStorage):
    """
    S3-compatible ObjectStorage (AWS S3, Cloudflare R2, MinIO) using
    pure Python stdlib AWS SigV4 canonical signing and presigned URLs.
    """

    def __init__(
        self,
        bucket: str,
        access_key: str,
        secret_key: str,
        region: str = "us-east-1",
        endpoint_url: Optional[str] = None,
        session_token: Optional[str] = None,
        use_path_style: Optional[bool] = None,
    ) -> None:
        self.bucket = bucket
        self.access_key = access_key
        self.secret_key = secret_key
        self.region = region
        self.session_token = session_token
        if endpoint_url:
            self.endpoint_url = endpoint_url.rstrip("/")
            self.use_path_style = True if use_path_style is None else use_path_style
        else:
            self.endpoint_url = f"https://s3.{region}.amazonaws.com"
            self.use_path_style = False if use_path_style is None else use_path_style

    def _object_url(self, key: str) -> str:
        clean_key = quote(key.lstrip("/"), safe="/-_.~")
        parsed = urlparse(self.endpoint_url)
        if self.use_path_style:
            base_path = parsed.path.rstrip("/")
            return f"{parsed.scheme}://{parsed.netloc}{base_path}/{self.bucket}/{clean_key}"
        return f"{parsed.scheme}://{self.bucket}.{parsed.netloc}/{clean_key}"

    def sign_headers(
        self,
        method: str,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        payload: bytes = b"",
        now: Optional[datetime] = None,
    ) -> Dict[str, str]:
        dt = now or datetime.now(timezone.utc)
        amz_date = dt.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = dt.strftime("%Y%m%d")

        parsed = urlparse(url)
        canonical_uri = parsed.path or "/"
        canonical_querystring = parsed.query
        payload_hash = hashlib.sha256(payload).hexdigest()

        hdrs: Dict[str, str] = {k.lower(): v.strip() for k, v in (headers or {}).items()}
        hdrs["host"] = parsed.netloc
        hdrs["x-amz-date"] = amz_date
        hdrs["x-amz-content-sha256"] = payload_hash
        if self.session_token:
            hdrs["x-amz-security-token"] = self.session_token

        signed_header_names = sorted(hdrs.keys())
        canonical_headers = "".join(f"{name}:{hdrs[name]}\n" for name in signed_header_names)
        signed_headers = ";".join(signed_header_names)

        canonical_request = "\n".join(
            [
                method.upper(),
                canonical_uri,
                canonical_querystring,
                canonical_headers,
                signed_headers,
                payload_hash,
            ]
        )

        credential_scope = f"{date_stamp}/{self.region}/s3/aws4_request"
        string_to_sign = "\n".join(
            [
                "AWS4-HMAC-SHA256",
                amz_date,
                credential_scope,
                hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
            ]
        )

        signing_key = _sigv4_signing_key(self.secret_key, date_stamp, self.region, "s3")
        signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

        hdrs["authorization"] = (
            f"AWS4-HMAC-SHA256 Credential={self.access_key}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )
        return hdrs

    async def presign_url(
        self,
        key: str,
        expires_in: int = 3600,
        method: str = "GET",
        now: Optional[datetime] = None,
    ) -> str:
        dt = now or datetime.now(timezone.utc)
        amz_date = dt.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = dt.strftime("%Y%m%d")
        credential_scope = f"{date_stamp}/{self.region}/s3/aws4_request"

        url = self._object_url(key)
        parsed = urlparse(url)
        canonical_uri = parsed.path or "/"

        query_params: Dict[str, str] = {
            "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
            "X-Amz-Credential": f"{self.access_key}/{credential_scope}",
            "X-Amz-Date": amz_date,
            "X-Amz-Expires": str(int(expires_in)),
            "X-Amz-SignedHeaders": "host",
        }
        if self.session_token:
            query_params["X-Amz-Security-Token"] = self.session_token

        canonical_qs = "&".join(
            f"{quote(k, safe='')}={quote(v, safe='')}"
            for k, v in sorted(query_params.items())
        )
        canonical_headers = f"host:{parsed.netloc}\n"
        canonical_request = "\n".join(
            [
                method.upper(),
                canonical_uri,
                canonical_qs,
                canonical_headers,
                "host",
                "UNSIGNED-PAYLOAD",
            ]
        )

        string_to_sign = "\n".join(
            [
                "AWS4-HMAC-SHA256",
                amz_date,
                credential_scope,
                hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
            ]
        )
        signing_key = _sigv4_signing_key(self.secret_key, date_stamp, self.region, "s3")
        signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

        return f"{parsed.scheme}://{parsed.netloc}{canonical_uri}?{canonical_qs}&X-Amz-Signature={signature}"

    async def put(
        self,
        key: str,
        data: bytes,
        content_type: str = "application/octet-stream",
        metadata: Optional[Dict[str, str]] = None,
    ) -> ObjectMeta:
        url = self._object_url(key)
        extra: Dict[str, str] = {"content-type": content_type}
        if metadata:
            for mk, mv in metadata.items():
                extra[f"x-amz-meta-{mk.lower()}"] = mv
        hdrs = self.sign_headers("PUT", url, headers=extra, payload=data)
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.put(url, content=data, headers=hdrs)
            resp.raise_for_status()
        etag = resp.headers.get("etag", "").strip('"') or hashlib.sha256(data).hexdigest()[:32]
        return ObjectMeta(
            key=key,
            size=len(data),
            content_type=content_type,
            etag=etag,
            last_modified=time.time(),
            metadata=dict(metadata) if metadata else {},
        )

    async def get(self, key: str) -> Optional[bytes]:
        url = self._object_url(key)
        hdrs = self.sign_headers("GET", url)
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(url, headers=hdrs)
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            return resp.content

    async def delete(self, key: str) -> bool:
        url = self._object_url(key)
        hdrs = self.sign_headers("DELETE", url)
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.delete(url, headers=hdrs)
            if resp.status_code == 404:
                return False
            resp.raise_for_status()
            return True

    async def head(self, key: str) -> Optional[ObjectMeta]:
        url = self._object_url(key)
        hdrs = self.sign_headers("HEAD", url)
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.head(url, headers=hdrs)
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            meta = {
                k[11:]: v
                for k, v in resp.headers.items()
                if k.lower().startswith("x-amz-meta-")
            }
            return ObjectMeta(
                key=key,
                size=int(resp.headers.get("content-length", "0")),
                content_type=resp.headers.get("content-type", "application/octet-stream"),
                etag=resp.headers.get("etag", "").strip('"'),
                metadata=meta,
            )


__all__ = [
    "ObjectMeta",
    "ObjectStorage",
    "LocalStorage",
    "S3Storage",
]
