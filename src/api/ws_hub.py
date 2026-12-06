import asyncio
import logging

import msgpack
from fastapi import WebSocket, WebSocketDisconnect

from src.config import DEFAULT_WORKSPACE_ID
from src.gen.contracts import ScenarioId, WsEnvelope

logger = logging.getLogger(__name__)


class MessagePackWsHub:
    def __init__(self) -> None:
        self._connections: dict[tuple[str, ScenarioId], set[WebSocket]] = {}
        self._lock: asyncio.Lock = asyncio.Lock()

    async def connect(
        self,
        workspace_id: str,
        scenario_id: ScenarioId,
        websocket: WebSocket,
    ) -> None:
        await websocket.accept()
        async with self._lock:
            key = (workspace_id, scenario_id)
            bucket = self._connections.get(key)
            if bucket is None:
                bucket = set()
                self._connections[key] = bucket
            bucket.add(websocket)

    def disconnect(
        self,
        workspace_id: str,
        scenario_id: ScenarioId,
        websocket: WebSocket,
    ) -> None:
        key = (workspace_id, scenario_id)
        bucket = self._connections.get(key)
        if bucket is None:
            return
        bucket.discard(websocket)
        if not bucket:
            self._connections.pop(key, None)

    def active_workspaces(self, scenario_id: ScenarioId | None = None) -> set[str]:
        result: set[str] = set()
        for (workspace_id, bucket_scenario), sockets in self._connections.items():
            if not sockets:
                continue
            if scenario_id is None or bucket_scenario == scenario_id:
                result.add(workspace_id)
        return result

    def connection_count(
        self,
        scenario_id: ScenarioId | None = None,
        workspace_id: str | None = None,
    ) -> int:
        total = 0
        for (bucket_ws, bucket_scenario), sockets in self._connections.items():
            if scenario_id is not None and bucket_scenario != scenario_id:
                continue
            if workspace_id is not None and bucket_ws != workspace_id:
                continue
            total += len(sockets)
        return total

    def _encode_envelope(self, envelope: WsEnvelope) -> bytes:
        packed: object = msgpack.packb(
            envelope.model_dump(mode="python"),
            use_bin_type=True,
        )
        if isinstance(packed, bytes):
            return packed
        if isinstance(packed, bytearray):
            return bytes(packed)
        raise TypeError("msgpack.packb did not return bytes")

    async def send_envelope(self, websocket: WebSocket, envelope: WsEnvelope) -> None:
        payload = self._encode_envelope(envelope)
        await websocket.send_bytes(payload)

    async def broadcast(
        self,
        envelope: WsEnvelope,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> None:
        key = (workspace_id, envelope.scenario_id)
        async with self._lock:
            targets = list(self._connections.get(key, ()))
        if not targets:
            return
        payload = self._encode_envelope(envelope)
        stale: list[WebSocket] = []
        for websocket in targets:
            try:
                await websocket.send_bytes(payload)
            except (WebSocketDisconnect, RuntimeError, OSError) as exc:
                logger.warning(
                    "Removing disconnected WebSocket from workspace=%s scenario=%s: %s",
                    workspace_id,
                    envelope.scenario_id,
                    exc,
                )
                stale.append(websocket)
        if stale:
            async with self._lock:
                bucket = self._connections.get(key)
                if bucket is not None:
                    for websocket in stale:
                        bucket.discard(websocket)
                    if not bucket:
                        self._connections.pop(key, None)
