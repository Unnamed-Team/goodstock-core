import time
from pathlib import Path
from uuid import uuid4

import msgpack
import pytest
from fastapi.testclient import TestClient

from src.api.http_app import create_app
from src.domain.schemas import (
    AcceptSubstituteResponse,
    HealthResponse,
    RushSimulationResponse,
    ScenarioResetResponse,
)
from src.gen.contracts import (
    ABMetrics,
    CheckoutResponse,
    ProductSpec,
    ReconciliationAlert,
    RestockTask,
    SkuInventoryState,
    StoreAnchorsContract,
    StoreEventPayload,
    WsEnvelope,
    WsInboundTelemetry,
)

CONTRACTS_DIR: Path = Path(__file__).resolve().parents[2] / "contracts"


def _make_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    app = create_app(
        db_path=tmp_path / f"goodstock_{uuid4().hex[:8]}.db",
        contracts_dir=CONTRACTS_DIR,
    )
    return TestClient(app)


def test_read_endpoints_health_products_inventory_anchors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        health_resp = client.get("/api/health")
        assert health_resp.status_code == 200
        health = HealthResponse.model_validate(health_resp.json())
        assert health.status == "ok"
        assert "sim_lider" in health.scenarios
        assert "live_camera" in health.scenarios

        products_resp = client.get("/api/products")
        assert products_resp.status_code == 200
        products = [ProductSpec.model_validate(item) for item in products_resp.json()]
        assert len(products) >= 10
        assert any(p.sku_id == "SKU-PAN-COMPLETO" for p in products)

        inventory_resp = client.get("/api/inventory", params={"scenario_id": "sim_lider"})
        assert inventory_resp.status_code == 200
        inventory = [SkuInventoryState.model_validate(item) for item in inventory_resp.json()]
        assert len(inventory) == len(products)

        anchors_resp = client.get("/api/scene/anchors")
        assert anchors_resp.status_code == 200
        anchors = StoreAnchorsContract.model_validate(anchors_resp.json())
        assert len(anchors.bays) > 0
        assert len(anchors.cameras) > 0


def test_simulate_rush_tasks_alerts_and_restock_flow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        rush_resp = client.post("/api/scenarios/sim_lider/simulate-rush")
        assert rush_resp.status_code == 200
        rush = RushSimulationResponse.model_validate(rush_resp.json())
        assert rush.events_applied > 0
        assert rush.top_task_sku_id == "SKU-PAN-COMPLETO"

        tasks_resp = client.get("/api/tasks", params={"scenario_id": "sim_lider"})
        assert tasks_resp.status_code == 200
        tasks = [RestockTask.model_validate(item) for item in tasks_resp.json()]
        assert len(tasks) > 0
        assert tasks[0].sku_id == "SKU-PAN-COMPLETO"
        assert tasks[0].priority_rank == 1

        alerts_resp = client.get("/api/alerts", params={"scenario_id": "sim_lider"})
        assert alerts_resp.status_code == 200
        alerts = [ReconciliationAlert.model_validate(item) for item in alerts_resp.json()]
        pending_alerts = [a for a in alerts if a.status == "PENDING_REVIEW"]
        assert len(pending_alerts) >= 1

        metrics_before = ABMetrics.model_validate(
            client.get("/api/metrics", params={"scenario_id": "sim_lider"}).json()
        )
        products_by_sku = {
            item["sku_id"]: ProductSpec.model_validate(item)
            for item in client.get("/api/products").json()
        }

        restock_resp = client.post(
            "/api/tasks/SKU-PAN-COMPLETO/restock",
            json={"scenario_id": "sim_lider"},
        )
        assert restock_resp.status_code == 200

        inventory_after = {
            item["sku_id"]: SkuInventoryState.model_validate(item)
            for item in client.get("/api/inventory", params={"scenario_id": "sim_lider"}).json()
        }
        assert (
            inventory_after["SKU-PAN-COMPLETO"].observed_shelf_stock
            == products_by_sku["SKU-PAN-COMPLETO"].shelf_capacity
        )

        metrics_after = ABMetrics.model_validate(
            client.get("/api/metrics", params={"scenario_id": "sim_lider"}).json()
        )
        assert metrics_after.completed_restocks == metrics_before.completed_restocks + 1

        tasks_after = [
            RestockTask.model_validate(item)
            for item in client.get("/api/tasks", params={"scenario_id": "sim_lider"}).json()
        ]
        pan_tasks = [t for t in tasks_after if t.sku_id == "SKU-PAN-COMPLETO"]
        assert len(pan_tasks) == 0


def test_checkout_rescue_and_substitute_acceptance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        inv_map = {
            item["sku_id"]: SkuInventoryState.model_validate(item)
            for item in client.get("/api/inventory", params={"scenario_id": "sim_lider"}).json()
        }
        initial_pan_stock = inv_map["SKU-PAN-COMPLETO"].observed_shelf_stock
        deplete_resp = client.post(
            "/api/events",
            json={
                "event_id": f"deplete-pan-{uuid4().hex[:8]}",
                "scenario_id": "sim_lider",
                "sku_id": "SKU-PAN-COMPLETO",
                "event_type": "SHELF_REMOVAL",
                "quantity": initial_pan_stock,
                "confidence": 0.96,
                "camera_id": "CAM-PASILLO-01",
                "timestamp_ms": int(time.time() * 1000),
            },
        )
        assert deplete_resp.status_code == 200

        inv_after = {
            item["sku_id"]: SkuInventoryState.model_validate(item)
            for item in client.get("/api/inventory", params={"scenario_id": "sim_lider"}).json()
        }
        assert inv_after["SKU-PAN-COMPLETO"].available_online == 0

        metrics_before = ABMetrics.model_validate(
            client.get("/api/metrics", params={"scenario_id": "sim_lider"}).json()
        )

        order_key = f"order-rescue-{uuid4().hex[:8]}"
        checkout_resp = client.post(
            "/api/orders/checkout",
            headers={"Idempotency-Key": order_key},
            json={
                "scenario_id": "sim_lider",
                "items": [
                    {"sku_id": "SKU-PAN-COMPLETO", "quantity": 1},
                    {"sku_id": "SKU-VIENESA-5UN", "quantity": 1},
                    {"sku_id": "SKU-PALTA-HASS", "quantity": 1},
                ],
            },
        )
        assert checkout_resp.status_code == 200
        checkout = CheckoutResponse.model_validate(checkout_resp.json())
        assert checkout.order_id == order_key
        assert checkout.approved is False

        pan_line = next(r for r in checkout.results if r.sku_id == "SKU-PAN-COMPLETO")
        assert pan_line.status == "RESCUE_OFFERED"
        assert pan_line.rescue_offer is not None

        offer = pan_line.rescue_offer
        sub_resp = client.post(
            "/api/orders/substitute",
            json={
                "scenario_id": "sim_lider",
                "order_id": checkout.order_id,
                "original_sku_id": offer.original_sku_id,
                "substitute_sku_id": offer.substitute_sku_id,
                "quantity": 1,
                "discounted_price_clp": offer.discounted_price_clp,
            },
        )
        assert sub_resp.status_code == 200
        sub = AcceptSubstituteResponse.model_validate(sub_resp.json())
        assert sub.substitute_sku_id == offer.substitute_sku_id
        assert sub.saved_revenue_clp == offer.discounted_price_clp

        metrics_after = ABMetrics.model_validate(
            client.get("/api/metrics", params={"scenario_id": "sim_lider"}).json()
        )
        assert metrics_after.goodstock_rescued_sales == metrics_before.goodstock_rescued_sales + 1
        assert (
            metrics_after.goodstock_rescued_revenue_clp
            == metrics_before.goodstock_rescued_revenue_clp + offer.discounted_price_clp
        )


def test_alert_review_resolves_pending_alert(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        rush_resp = client.post("/api/scenarios/sim_lider/simulate-rush")
        assert rush_resp.status_code == 200

        alerts = [
            ReconciliationAlert.model_validate(item)
            for item in client.get("/api/alerts", params={"scenario_id": "sim_lider"}).json()
        ]
        pending = next(a for a in alerts if a.status == "PENDING_REVIEW")

        review_resp = client.post(
            f"/api/alerts/{pending.alert_id}/review",
            json={
                "scenario_id": "sim_lider",
                "action": "APPROVE_ADJUSTMENT",
                "note": "Verified on aisle camera",
            },
        )
        assert review_resp.status_code == 200
        resolved = ReconciliationAlert.model_validate(review_resp.json())
        assert resolved.alert_id == pending.alert_id
        assert resolved.status == "APPROVED_ADJUSTMENT"
        assert resolved.resolved_at_ms is not None
        assert resolved.resolution_note == "Verified on aisle camera"

        alerts_after = [
            ReconciliationAlert.model_validate(item)
            for item in client.get("/api/alerts", params={"scenario_id": "sim_lider"}).json()
        ]
        updated = next(a for a in alerts_after if a.alert_id == pending.alert_id)
        assert updated.status == "APPROVED_ADJUSTMENT"


def test_binary_msgpack_websocket_snapshot_ingest_and_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with (
        _make_client(tmp_path, monkeypatch) as client,
        client.websocket_connect("/ws/sim_lider") as ws,
    ):
        initial_raw = ws.receive_bytes()
        initial_env = WsEnvelope.model_validate(msgpack.unpackb(initial_raw, raw=False))
        assert initial_env.frame_type == "STATE_SNAPSHOT"
        assert initial_env.scenario_id == "sim_lider"
        initial_seq = initial_env.seq

        event_id = f"ws-evt-{uuid4().hex[:8]}"
        inbound_ingest = WsInboundTelemetry(
            kind="INGEST_EVENT",
            scenario_id="sim_lider",
            last_seq=initial_seq,
            event=StoreEventPayload(
                event_id=event_id,
                scenario_id="sim_lider",
                sku_id="SKU-PAN-COMPLETO",
                event_type="SHELF_REMOVAL",
                quantity=2,
                confidence=0.95,
                camera_id="CAM-PASILLO-01",
                timestamp_ms=int(time.time() * 1000),
            ),
        )
        ws.send_bytes(
            msgpack.packb(inbound_ingest.model_dump(mode="python"), use_bin_type=True)
        )

        received_frames: list[WsEnvelope] = []
        ack_env: WsEnvelope | None = None
        for _ in range(3):
            frame_raw = ws.receive_bytes()
            frame_env = WsEnvelope.model_validate(msgpack.unpackb(frame_raw, raw=False))
            received_frames.append(frame_env)
            if frame_env.frame_type == "EVENT_ACK":
                ack_env = frame_env
                break

        assert ack_env is not None
        assert ack_env.ack_event_id == event_id
        assert ack_env.seq > initial_seq
        assert all(frame.seq >= initial_seq for frame in received_frames)

        req_snapshot = WsInboundTelemetry(
            kind="REQUEST_SNAPSHOT",
            scenario_id="sim_lider",
            last_seq=ack_env.seq,
        )
        ws.send_bytes(
            msgpack.packb(req_snapshot.model_dump(mode="python"), use_bin_type=True)
        )
        snap_raw = ws.receive_bytes()
        snap_env = WsEnvelope.model_validate(msgpack.unpackb(snap_raw, raw=False))
        assert snap_env.frame_type == "STATE_SNAPSHOT"
        assert snap_env.scenario_id == "sim_lider"
        assert snap_env.seq >= ack_env.seq


def test_reset_sim_lider_does_not_affect_live_camera(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        products_by_sku = {
            item["sku_id"]: ProductSpec.model_validate(item)
            for item in client.get("/api/products").json()
        }

        assert client.post("/api/scenarios/sim_lider/simulate-rush").status_code == 200

        live_event_resp = client.post(
            "/api/events",
            json={
                "event_id": f"live-evt-{uuid4().hex[:8]}",
                "scenario_id": "live_camera",
                "sku_id": "SKU-VIENESA-5UN",
                "event_type": "SHELF_REMOVAL",
                "quantity": 3,
                "confidence": 0.93,
                "camera_id": "CAM-PASILLO-01",
                "timestamp_ms": int(time.time() * 1000),
            },
        )
        assert live_event_resp.status_code == 200

        live_before_reset = {
            item["sku_id"]: SkuInventoryState.model_validate(item)
            for item in client.get("/api/inventory", params={"scenario_id": "live_camera"}).json()
        }
        expected_live_vienesa = products_by_sku["SKU-VIENESA-5UN"].initial_stock - 3
        assert live_before_reset["SKU-VIENESA-5UN"].observed_shelf_stock == expected_live_vienesa

        reset_resp = client.post("/api/scenarios/sim_lider/reset")
        assert reset_resp.status_code == 200
        reset_data = ScenarioResetResponse.model_validate(reset_resp.json())
        assert reset_data.scenario_id == "sim_lider"
        assert reset_data.sku_count == len(products_by_sku)

        sim_after_reset = {
            item["sku_id"]: SkuInventoryState.model_validate(item)
            for item in client.get("/api/inventory", params={"scenario_id": "sim_lider"}).json()
        }
        for sku_id, spec in products_by_sku.items():
            assert sim_after_reset[sku_id].observed_shelf_stock == spec.initial_stock
            assert sim_after_reset[sku_id].pending_removals == 0

        sim_alerts_after = client.get("/api/alerts", params={"scenario_id": "sim_lider"}).json()
        assert sim_alerts_after == []

        live_after_reset = {
            item["sku_id"]: SkuInventoryState.model_validate(item)
            for item in client.get("/api/inventory", params={"scenario_id": "live_camera"}).json()
        }
        assert live_after_reset["SKU-VIENESA-5UN"].observed_shelf_stock == expected_live_vienesa
        assert live_after_reset["SKU-VIENESA-5UN"].pending_removals == 3
