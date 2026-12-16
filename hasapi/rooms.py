"""
KilatPy WebSocket Rooms, Pub/Sub & Presence (`RoomHub`).
Pure Python stdlib asyncio implementation.
"""

from __future__ import annotations

import asyncio
import inspect
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional


@dataclass
class RoomMember:
    """Connected client inside a room."""

    client_id: str
    meta: Dict[str, Any] = field(default_factory=dict)
    send_fn: Optional[Callable[[Any], Any]] = None
    joined_at: float = field(default_factory=time.time)

    def to_presence(self) -> Dict[str, Any]:
        return {
            "client_id": self.client_id,
            "meta": dict(self.meta),
            "joined_at": self.joined_at,
        }


class RoomHub:
    """
    Asyncio-safe in-memory WebSocket Room, Pub/Sub & Presence hub.
    """

    def __init__(self, prune_failed: bool = True) -> None:
        self._lock = asyncio.Lock()
        self._rooms: Dict[str, Dict[str, RoomMember]] = {}
        self._prune_failed = prune_failed

    async def join(
        self,
        room: str,
        client_id: str,
        meta: Optional[Dict[str, Any]] = None,
        send_fn: Optional[Callable[[Any], Any]] = None,
    ) -> RoomMember:
        """Add or update `client_id` in `room` with optional `meta` and `send_fn`."""
        member = RoomMember(
            client_id=client_id,
            meta=dict(meta) if meta else {},
            send_fn=send_fn,
        )
        async with self._lock:
            members = self._rooms.setdefault(room, {})
            members[client_id] = member
        return member

    async def leave(self, room: str, client_id: str) -> bool:
        """Remove `client_id` from `room`. Returns `True` if the client was present."""
        async with self._lock:
            members = self._rooms.get(room)
            if not members or client_id not in members:
                return False
            del members[client_id]
            if not members:
                del self._rooms[room]
            return True

    async def leave_all(self, client_id: str) -> List[str]:
        """Remove `client_id` from all rooms and return the list of left room names."""
        left: List[str] = []
        async with self._lock:
            empty_rooms: List[str] = []
            for room, members in self._rooms.items():
                if client_id in members:
                    del members[client_id]
                    left.append(room)
                    if not members:
                        empty_rooms.append(room)
            for room in empty_rooms:
                del self._rooms[room]
        return left

    async def broadcast(
        self,
        room: str,
        payload: Any,
        except_client_id: Optional[str] = None,
    ) -> int:
        """
        Broadcast `payload` to all members in `room` (excluding `except_client_id`).
        Returns the number of successful deliveries.
        """
        async with self._lock:
            members = list(self._rooms.get(room, {}).values())

        delivered = 0
        failed_ids: List[str] = []
        for member in members:
            if except_client_id is not None and member.client_id == except_client_id:
                continue
            if member.send_fn is None:
                continue
            try:
                res = member.send_fn(payload)
                if inspect.isawaitable(res):
                    await res
                delivered += 1
            except Exception:
                failed_ids.append(member.client_id)

        if self._prune_failed and failed_ids:
            async with self._lock:
                room_members = self._rooms.get(room)
                if room_members:
                    for cid in failed_ids:
                        room_members.pop(cid, None)
                    if not room_members:
                        del self._rooms[room]

        return delivered

    async def publish(
        self,
        room: str,
        payload: Any,
        except_client_id: Optional[str] = None,
    ) -> int:
        """Alias for `broadcast()`."""
        return await self.broadcast(room, payload, except_client_id=except_client_id)

    async def presence(self, room: str) -> List[Dict[str, Any]]:
        """Return presence snapshots for all members currently in `room`."""
        async with self._lock:
            members = list(self._rooms.get(room, {}).values())
        return [m.to_presence() for m in members]

    async def rooms(self) -> List[str]:
        """Return active room names."""
        async with self._lock:
            return list(self._rooms.keys())

    async def count(self, room: str) -> int:
        """Return number of members in `room`."""
        async with self._lock:
            return len(self._rooms.get(room, {}))


__all__ = ["RoomMember", "RoomHub"]
