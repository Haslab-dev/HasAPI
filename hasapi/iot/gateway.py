"""
IoT Gateway helpers: Device Shadow Store (`ShadowStore`) with MQTT delta publishing,
and OTA Firmware HTTP routes (`register_ota_routes`) with Byte-Range `206 Partial Content`.
Zero external dependencies — uses only Python standard library (`hashlib`, `json`, `pathlib`).
"""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from ..core.request import FastRequest
from ..core.response import FastJSONResponse, FastResponse
from .mqtt import MqttBroker


def _deep_merge(target: Dict[str, Any], patch: Dict[str, Any]) -> Dict[str, Any]:
    for key, val in patch.items():
        if val is None:
            target.pop(key, None)
        elif isinstance(val, dict) and isinstance(target.get(key), dict):
            _deep_merge(target[key], val)
        else:
            target[key] = copy.deepcopy(val)
    return target


def _compute_delta(desired: Dict[str, Any], reported: Dict[str, Any]) -> Dict[str, Any]:
    diff: Dict[str, Any] = {}
    for key, d_val in desired.items():
        if key not in reported:
            diff[key] = copy.deepcopy(d_val)
            continue
        r_val = reported[key]
        if isinstance(d_val, dict) and isinstance(r_val, dict):
            sub = _compute_delta(d_val, r_val)
            if sub:
                diff[key] = sub
        elif d_val != r_val:
            diff[key] = copy.deepcopy(d_val)
    return diff


class ShadowStore:
    """
    In-memory Device Shadow state store (`reported` / `desired` / `delta`)
    with optional automatic MQTT delta publishing to `$things/{device_id}/shadow/update/delta`.
    """

    def __init__(self, broker: Optional[MqttBroker] = None) -> None:
        self.broker = broker
        self._shadows: Dict[str, Dict[str, Any]] = {}

    def _ensure(self, device_id: str) -> Dict[str, Any]:
        if device_id not in self._shadows:
            self._shadows[device_id] = {
                "reported": {},
                "desired": {},
                "version": 0,
            }
        return self._shadows[device_id]

    def update_reported(self, device_id: str, state: Dict[str, Any]) -> Dict[str, Any]:
        doc = self._ensure(device_id)
        _deep_merge(doc["reported"], state)
        doc["version"] += 1
        return self.get(device_id)

    def update_desired(self, device_id: str, state: Dict[str, Any]) -> Dict[str, Any]:
        doc = self._ensure(device_id)
        _deep_merge(doc["desired"], state)
        doc["version"] += 1

        delta_state = _compute_delta(doc["desired"], doc["reported"])
        if self.broker is not None and delta_state:
            topic = f"$things/{device_id}/shadow/update/delta"
            payload = json.dumps({"state": delta_state, "version": doc["version"]}).encode("utf-8")
            self.broker.publish(topic, payload)

        return self.get(device_id)

    def delta(self, device_id: str) -> Dict[str, Any]:
        doc = self._shadows.get(device_id)
        if doc is None:
            return {}
        return _compute_delta(doc["desired"], doc["reported"])

    def get(self, device_id: str) -> Dict[str, Any]:
        doc = self._shadows.get(device_id)
        if doc is None:
            return {"reported": {}, "desired": {}, "delta": {}, "version": 0}
        return {
            "reported": copy.deepcopy(doc["reported"]),
            "desired": copy.deepcopy(doc["desired"]),
            "delta": _compute_delta(doc["desired"], doc["reported"]),
            "version": doc["version"],
        }


def _parse_byte_range(range_header: str, total_size: int) -> Optional[Tuple[int, int]]:
    if not range_header.startswith("bytes="):
        return None
    spec = range_header[6:].strip()
    if "," in spec or "-" not in spec:
        return None
    start_str, end_str = spec.split("-", 1)
    try:
        if not start_str:
            # Suffix byte range: bytes=-N
            suffix = int(end_str)
            if suffix <= 0 or total_size == 0:
                return None
            start = max(0, total_size - suffix)
            end = total_size - 1
            return start, end
        start = int(start_str)
        end = int(end_str) if end_str else total_size - 1
    except ValueError:
        return None

    if start < 0 or start >= total_size or end < start:
        return None
    return start, min(end, total_size - 1)


def register_ota_routes(
    app: Any,
    prefix: str = "/ota",
    firmware_dir: str | Path = ".",
) -> None:
    """
    Register OTA firmware update HTTP endpoints on a KilatPy/HasAPI `app`:
    - `GET {prefix}/manifest.json`
    - `GET {prefix}/firmware/:filename` (with HTTP `Range` -> `206 Partial Content`)
    """
    base_prefix = "/" + prefix.strip("/") if prefix.strip("/") else ""
    fw_root = Path(firmware_dir).resolve()

    @app.get(f"{base_prefix}/manifest.json")
    async def ota_manifest():
        explicit = fw_root / "manifest.json"
        if explicit.is_file():
            return FastResponse(
                explicit.read_bytes(),
                status=200,
                content_type="application/json",
            )

        files = []
        if fw_root.is_dir():
            for entry in sorted(fw_root.iterdir(), key=lambda p: p.name):
                if entry.is_file() and entry.name != "manifest.json":
                    data = entry.read_bytes()
                    files.append(
                        {
                            "name": entry.name,
                            "size": len(data),
                            "sha256": hashlib.sha256(data).hexdigest(),
                        }
                    )
        return {"files": files}

    @app.get(f"{base_prefix}/firmware/:filename")
    async def ota_firmware(request: FastRequest):
        filename = request.param("filename") or ""
        if not filename or Path(filename).name != filename:
            return FastJSONResponse({"error": "Invalid filename"}, status=400)

        target = (fw_root / filename).resolve()
        if target.parent != fw_root or not target.is_file():
            return FastJSONResponse({"error": "Firmware not found"}, status=404)

        data = target.read_bytes()
        total = len(data)
        range_hdr = request.headers.get("range")

        if range_hdr:
            parsed = _parse_byte_range(range_hdr, total)
            if parsed is None:
                return FastResponse(
                    b"",
                    status=416,
                    headers={"content-range": f"bytes */{total}"},
                    content_type="application/octet-stream",
                )
            start, end = parsed
            chunk = data[start : end + 1]
            return FastResponse(
                chunk,
                status=206,
                headers={
                    "content-range": f"bytes {start}-{end}/{total}",
                    "accept-ranges": "bytes",
                },
                content_type="application/octet-stream",
            )

        return FastResponse(
            data,
            status=200,
            headers={"accept-ranges": "bytes"},
            content_type="application/octet-stream",
        )


__all__ = ["ShadowStore", "register_ota_routes"]
