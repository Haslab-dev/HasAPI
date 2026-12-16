"""
Pure Python RFC 8949 CBOR (Concise Binary Object Representation) encoder & decoder.
Zero external dependencies — uses only Python standard library (`struct`).
"""

from __future__ import annotations

import struct
from typing import Any, Tuple

_BREAK = object()


class CborError(ValueError):
    """Raised when CBOR encoding or decoding fails."""


def _encode_uint(major: int, n: int) -> bytes:
    """Encode a CBOR major type (0..7) with an unsigned integer argument."""
    mt = major << 5
    if n < 24:
        return bytes((mt | n,))
    if n < 0x100:
        return struct.pack(">BB", mt | 24, n)
    if n < 0x10000:
        return struct.pack(">BH", mt | 25, n)
    if n < 0x100000000:
        return struct.pack(">BI", mt | 26, n)
    if n < 0x10000000000000000:
        return struct.pack(">BQ", mt | 27, n)
    raise CborError(f"Integer out of 64-bit CBOR range: {n}")


def _encode_into(value: Any, buf: bytearray) -> None:
    if value is None:
        buf.append(0xF6)
        return
    if isinstance(value, bool):
        buf.append(0xF5 if value else 0xF4)
        return
    if isinstance(value, int):
        if value >= 0:
            buf.extend(_encode_uint(0, value))
        else:
            buf.extend(_encode_uint(1, -1 - value))
        return
    if isinstance(value, float):
        buf.append(0xFB)
        buf.extend(struct.pack(">d", value))
        return
    if isinstance(value, (bytes, bytearray)):
        buf.extend(_encode_uint(2, len(value)))
        buf.extend(value)
        return
    if isinstance(value, str):
        raw = value.encode("utf-8")
        buf.extend(_encode_uint(3, len(raw)))
        buf.extend(raw)
        return
    if isinstance(value, (list, tuple)):
        buf.extend(_encode_uint(4, len(value)))
        for item in value:
            _encode_into(item, buf)
        return
    if isinstance(value, dict):
        buf.extend(_encode_uint(5, len(value)))
        for k, v in value.items():
            _encode_into(k, buf)
            _encode_into(v, buf)
        return
    raise CborError(f"Unsupported type for CBOR encoding: {type(value).__name__}")


def cbor_encode(value: Any) -> bytes:
    """Encode a Python value into RFC 8949 CBOR bytes."""
    buf = bytearray()
    _encode_into(value, buf)
    return bytes(buf)


def _read_arg(data: bytes, offset: int, ai: int) -> Tuple[int, int]:
    if ai < 24:
        return ai, offset
    if ai == 24:
        if offset + 1 > len(data):
            raise CborError("Unexpected end of CBOR data")
        return data[offset], offset + 1
    if ai == 25:
        if offset + 2 > len(data):
            raise CborError("Unexpected end of CBOR data")
        return struct.unpack_from(">H", data, offset)[0], offset + 2
    if ai == 26:
        if offset + 4 > len(data):
            raise CborError("Unexpected end of CBOR data")
        return struct.unpack_from(">I", data, offset)[0], offset + 4
    if ai == 27:
        if offset + 8 > len(data):
            raise CborError("Unexpected end of CBOR data")
        return struct.unpack_from(">Q", data, offset)[0], offset + 8
    raise CborError(f"Invalid CBOR additional info: {ai}")


_MAX_CBOR_DEPTH = 64


def _decode_at(data: bytes, offset: int, depth: int = 0) -> Tuple[Any, int]:
    if depth > _MAX_CBOR_DEPTH:
        raise CborError(f"CBOR nesting depth exceeds limit ({_MAX_CBOR_DEPTH})")
    if offset >= len(data):
        raise CborError("Unexpected end of CBOR data")

    initial = data[offset]
    offset += 1
    major = initial >> 5
    ai = initial & 0x1F

    if major == 0:  # unsigned int
        val, offset = _read_arg(data, offset, ai)
        return val, offset

    if major == 1:  # negative int
        val, offset = _read_arg(data, offset, ai)
        return -1 - val, offset

    if major == 2:  # byte string
        if ai == 31:
            chunks = bytearray()
            while True:
                item, offset = _decode_at(data, offset)
                if item is _BREAK:
                    break
                if not isinstance(item, bytes):
                    raise CborError("Expected bytes chunk in indefinite-length byte string")
                chunks.extend(item)
            return bytes(chunks), offset
        length, offset = _read_arg(data, offset, ai)
        end = offset + length
        if end > len(data):
            raise CborError("Truncated CBOR byte string")
        return data[offset:end], end

    if major == 3:  # text string
        if ai == 31:
            parts = []
            while True:
                item, offset = _decode_at(data, offset)
                if item is _BREAK:
                    break
                if not isinstance(item, str):
                    raise CborError("Expected str chunk in indefinite-length text string")
                parts.append(item)
            return "".join(parts), offset
        length, offset = _read_arg(data, offset, ai)
        end = offset + length
        if end > len(data):
            raise CborError("Truncated CBOR text string")
        try:
            return data[offset:end].decode("utf-8"), end
        except UnicodeDecodeError as exc:
            raise CborError(f"Invalid UTF-8 in CBOR text string: {exc}") from exc

    if major == 4:  # array
        if ai == 31:
            items = []
            while True:
                item, offset = _decode_at(data, offset, depth + 1)
                if item is _BREAK:
                    break
                items.append(item)
            return items, offset
        length, offset = _read_arg(data, offset, ai)
        if length > len(data) - offset:
            raise CborError("Truncated CBOR array")
        items = []
        for _ in range(length):
            item, offset = _decode_at(data, offset, depth + 1)
            items.append(item)
        return items, offset

    if major == 5:  # map
        if ai == 31:
            mapping = {}
            while True:
                key, offset = _decode_at(data, offset, depth + 1)
                if key is _BREAK:
                    break
                val, offset = _decode_at(data, offset, depth + 1)
                if val is _BREAK:
                    raise CborError("Unexpected break in CBOR map value")
                try:
                    mapping[key] = val
                except TypeError as exc:
                    raise CborError(f"Unhashable CBOR map key: {type(key).__name__}") from exc
            return mapping, offset
        length, offset = _read_arg(data, offset, ai)
        if length * 2 > len(data) - offset:
            raise CborError("Truncated CBOR map")
        mapping = {}
        for _ in range(length):
            key, offset = _decode_at(data, offset, depth + 1)
            val, offset = _decode_at(data, offset, depth + 1)
            try:
                mapping[key] = val
            except TypeError as exc:
                raise CborError(f"Unhashable CBOR map key: {type(key).__name__}") from exc
        return mapping, offset

    if major == 6:  # semantic tag (unwrap tagged value)
        _, offset = _read_arg(data, offset, ai)
        return _decode_at(data, offset, depth + 1)

    if major == 7:  # floats & simple values
        if ai == 20:
            return False, offset
        if ai == 21:
            return True, offset
        if ai in (22, 23):
            return None, offset
        if ai == 24:
            if offset + 1 > len(data):
                raise CborError("Unexpected end of CBOR data")
            return data[offset], offset + 1
        if ai == 25:  # float16
            if offset + 2 > len(data):
                raise CborError("Unexpected end of CBOR data")
            return struct.unpack_from(">e", data, offset)[0], offset + 2
        if ai == 26:  # float32
            if offset + 4 > len(data):
                raise CborError("Unexpected end of CBOR data")
            return struct.unpack_from(">f", data, offset)[0], offset + 4
        if ai == 27:  # float64
            if offset + 8 > len(data):
                raise CborError("Unexpected end of CBOR data")
            return struct.unpack_from(">d", data, offset)[0], offset + 8
        if ai == 31:
            return _BREAK, offset
        return ai, offset

    raise CborError(f"Unsupported CBOR major type: {major}")


def cbor_decode(data: bytes) -> Any:
    """Decode RFC 8949 CBOR bytes into a Python value."""
    if not data:
        raise CborError("Empty CBOR payload")
    value, offset = _decode_at(data, 0)
    if value is _BREAK:
        raise CborError("Unexpected CBOR break byte")
    if offset != len(data):
        raise CborError(f"Trailing bytes after CBOR value ({len(data) - offset} bytes)")
    return value


__all__ = ["CborError", "cbor_encode", "cbor_decode"]
