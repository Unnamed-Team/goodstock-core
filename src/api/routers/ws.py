import logging

import msgpack
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from pydantic import ValidationError

from src.api.dependencies import WsRuntimeDep
from src.domain.exceptions import GoodStockDomainError
from src.gen.contracts import ScenarioId, WsInboundTelemetry

logger = logging.getLogger(__name__)
router = APIRouter()


@router.websocket("/ws/{scenario_id}")
async def websocket_endpoint(
    websocket: WebSocket,
    scenario_id: ScenarioId,
    runtime: WsRuntimeDep,
) -> None:
    origin = websocket.headers.get("origin")
    if origin is not None and origin.strip().rstrip("/") not in runtime.allowed_origins:
        logger.warning("Rejected WebSocket connection from disallowed origin=%s", origin)
        await websocket.close(code=1008)
        return

    await runtime.ws_hub.connect(scenario_id, websocket)
    try:
        await runtime.ws_hub.send_envelope(
            websocket,
            await runtime.build_envelope(scenario_id, "STATE_SNAPSHOT"),
        )
        while True:
            raw_bytes = await websocket.receive_bytes()
            try:
                unpacked: object = msgpack.unpackb(raw_bytes, raw=False)
                inbound = WsInboundTelemetry.model_validate(unpacked)
            except (
                ValidationError,
                ValueError,
                TypeError,
                msgpack.ExtraData,
                msgpack.UnpackException,
            ) as exc:
                logger.warning("Ignored malformed WS frame on scenario=%s: %s", scenario_id, exc)
                continue

            if inbound.kind == "REQUEST_SNAPSHOT":
                await runtime.ws_hub.send_envelope(
                    websocket,
                    await runtime.build_envelope(scenario_id, "STATE_SNAPSHOT"),
                )
            elif inbound.kind == "PING":
                if scenario_id == "live_camera":
                    runtime.mark_live_camera_signal()
                await runtime.ws_hub.send_envelope(
                    websocket,
                    await runtime.build_envelope(scenario_id, "EVENT_ACK"),
                )
            elif inbound.kind == "INGEST_EVENT" and inbound.event is not None:
                if scenario_id == "live_camera":
                    runtime.mark_live_camera_signal()
                event = inbound.event
                if event.scenario_id != scenario_id:
                    event = event.model_copy(update={"scenario_id": scenario_id})
                try:
                    ingest_resp = await runtime.repo.apply_event(event)
                except GoodStockDomainError as exc:
                    logger.warning(
                        "Rejected WS event_id=%s on scenario=%s: %s",
                        event.event_id,
                        scenario_id,
                        exc.message,
                    )
                    continue
                if not ingest_resp.deduplicated:
                    await runtime.recompute_and_broadcast(
                        scenario_id,
                        "INVENTORY_UPDATED",
                        ack_event_id=event.event_id,
                    )
                await runtime.ws_hub.send_envelope(
                    websocket,
                    await runtime.build_envelope(
                        scenario_id,
                        "EVENT_ACK",
                        ack_event_id=event.event_id,
                    ),
                )
    except WebSocketDisconnect:
        runtime.ws_hub.disconnect(scenario_id, websocket)
    except (RuntimeError, OSError) as exc:
        logger.warning("WebSocket session closed due to transport error: %s", exc)
        runtime.ws_hub.disconnect(scenario_id, websocket)
