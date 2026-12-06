import asyncio
import logging

import msgpack
from fastapi import WebSocket, WebSocketDisconnect

from src.gen.contracts import ScenarioId, WsEnvelope

SCENARIO_IDS: tuple[ScenarioId, ...] = ("sim_lider", "live_camera")
logger = logging.getLogger(__name__)


class MessagePackWsHub:
    def __init__(self) -> None:
        self._connections: dict[ScenarioId, set[WebSocket]] = {
            scenario_id: set() for scenario_id in SCENARIO_IDS
        }
        self._lock: asyncio.Lock = asyncio.Lock()

    async def connect(self, scenario_id: ScenarioId, websocket: WebSocket) -> None:
        await websocket.accept()
        async with self._lock:
            self._connections[scenario_id].add(websocket)

    def disconnect(self, scenario_id: ScenarioId, websocket: WebSocket) -> None:
        self._connections[scenario_id].discard(websocket)

    def connection_count(self, scenario_id: ScenarioId | None = None) -> int:
        if scenario_id is not None:
            return len(self._connections[scenario_id])
        return sum(len(sockets) for sockets in self._connections.values())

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

    async def broadcast(self, envelope: WsEnvelope) -> None:
        async with self._lock:
            targets = list(self._connections[envelope.scenario_id])
        if not targets:
            return
        payload = self._encode_envelope(envelope)
        stale: list[WebSocket] = []
        for websocket in targets:
            try:
                await websocket.send_bytes(payload)
            except (WebSocketDisconnect, RuntimeError, OSError) as exc:
                logger.warning(
                    "Removing disconnected WebSocket from scenario=%s during broadcast: %s",
                    envelope.scenario_id,
                    exc,
                )
                stale.append(websocket)
        if stale:
            async with self._lock:
                bucket = self._connections[envelope.scenario_id]
                for websocket in stale:
                    bucket.discard(websocket)
