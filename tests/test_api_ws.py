import json
import os
import time
from pathlib import Path
from uuid import uuid4

import msgpack
import pytest
from fastapi import WebSocketDisconnect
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
    CatalogContract,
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
        assert health.live_camera_connected is False

        live_event_resp = client.post(
            "/api/events",
            json={
                "event_id": f"cam-hb-{uuid4().hex[:8]}",
                "scenario_id": "live_camera",
                "sku_id": "SKU-PAN-COMPLETO",
                "event_type": "SHELF_REMOVAL",
                "quantity": 1,
                "confidence": 0.95,
                "camera_id": "CAM-1",
                "reservation_id": None,
                "timestamp_ms": int(time.time() * 1000),
            },
        )
        assert live_event_resp.status_code == 200
        health_after_cam = HealthResponse.model_validate(client.get("/api/health").json())
        assert health_after_cam.live_camera_connected is True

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
            "/api/tasks/SKU-PAN-COMPLETO/dispatch",
            json={"scenario_id": "sim_lider"},
        )
        assert restock_resp.status_code == 200
        assert restock_resp.json()["assignment_status"] == "DISPATCHED"

        tasks_dispatched = [
            RestockTask.model_validate(item)
            for item in client.get("/api/tasks", params={"scenario_id": "sim_lider"}).json()
        ]
        pan_dispatched = [t for t in tasks_dispatched if t.sku_id == "SKU-PAN-COMPLETO"]
        assert len(pan_dispatched) == 1
        assert pan_dispatched[0].assignment_status == "DISPATCHED"

        cancel_resp = client.post(
            "/api/tasks/SKU-PAN-COMPLETO/cancel-dispatch",
            json={"scenario_id": "sim_lider"},
        )
        assert cancel_resp.status_code == 200
        assert cancel_resp.json()["assignment_status"] == "IDLE"

        re_dispatch = client.post(
            "/api/tasks/SKU-PAN-COMPLETO/dispatch",
            json={"scenario_id": "sim_lider"},
        )
        assert re_dispatch.status_code == 200

        mid_replenish = client.post(
            "/api/events",
            json={
                "event_id": f"cam-mid-{uuid4().hex[:8]}",
                "scenario_id": "sim_lider",
                "sku_id": "SKU-PAN-COMPLETO",
                "event_type": "SHELF_REPLENISH",
                "quantity": 5,
                "confidence": 0.96,
                "camera_id": "CAM-PASILLO-01",
                "timestamp_ms": int(time.time() * 1000),
            },
        )
        assert mid_replenish.status_code == 200
        assert mid_replenish.json()["state"]["observed_shelf_stock"] == 6

        tasks_mid = [
            RestockTask.model_validate(item)
            for item in client.get("/api/tasks", params={"scenario_id": "sim_lider"}).json()
        ]
        pan_mid = [t for t in tasks_mid if t.sku_id == "SKU-PAN-COMPLETO"]
        assert len(pan_mid) == 1
        assert pan_mid[0].assignment_status == "RESTOCKING"

        full_capacity = products_by_sku["SKU-PAN-COMPLETO"].shelf_capacity
        finish_replenish = client.post(
            "/api/events",
            json={
                "event_id": f"cam-full-{uuid4().hex[:8]}",
                "scenario_id": "sim_lider",
                "sku_id": "SKU-PAN-COMPLETO",
                "event_type": "SHELF_REPLENISH",
                "quantity": full_capacity - 6,
                "confidence": 0.98,
                "camera_id": "CAM-PASILLO-01",
                "timestamp_ms": int(time.time() * 1000),
            },
        )
        assert finish_replenish.status_code == 200

        inventory_after = {
            item["sku_id"]: SkuInventoryState.model_validate(item)
            for item in client.get("/api/inventory", params={"scenario_id": "sim_lider"}).json()
        }
        assert inventory_after["SKU-PAN-COMPLETO"].observed_shelf_stock == full_capacity

        metrics_after = ABMetrics.model_validate(
            client.get("/api/metrics", params={"scenario_id": "sim_lider"}).json()
        )
        assert metrics_after.completed_restocks == metrics_before.completed_restocks + 1

        tasks_after = [
            RestockTask.model_validate(item)
            for item in client.get("/api/tasks", params={"scenario_id": "sim_lider"}).json()
        ]
        pan_tasks = [t for t in tasks_after if t.sku_id == "SKU-PAN-COMPLETO"]
        assert len(pan_tasks) == 1
        assert pan_tasks[0].units_to_restock == 0
        assert pan_tasks[0].observed_shelf_stock == full_capacity
        assert pan_tasks[0].assignment_status == "IDLE"
        assert tasks_after[-1].sku_id == "SKU-PAN-COMPLETO"


def test_checkout_rescue_and_substitute_acceptance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        inv_map = {
            item["sku_id"]: SkuInventoryState.model_validate(item)
            for item in client.get("/api/inventory", params={"scenario_id": "sim_lider"}).json()
        }
        initial_pan_online = inv_map["SKU-PAN-COMPLETO"].available_online
        deplete_resp = client.post(
            "/api/events",
            json={
                "event_id": f"deplete-pan-{uuid4().hex[:8]}",
                "scenario_id": "sim_lider",
                "sku_id": "SKU-PAN-COMPLETO",
                "event_type": "ORDER_RESERVED",
                "quantity": initial_pan_online,
                "confidence": 1.0,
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


def test_openapi_contract_completeness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    app = create_app(
        db_path=tmp_path / f"goodstock_{uuid4().hex[:8]}.db",
        contracts_dir=CONTRACTS_DIR,
    )
    spec = app.openapi()
    assert len(spec["servers"]) >= 1
    assert len(spec["tags"]) == 8

    live_ops: set[tuple[str, str]] = set()
    for path, methods in spec["paths"].items():
        for method, op in methods.items():
            live_ops.add((method.upper(), path))
            assert op.get("tags")
            assert op.get("operationId")
            assert op.get("summary")
            assert op.get("description")

    verify_external = os.getenv(
        "GOODSTOCK_VERIFY_EXTERNAL_CONTRACTS", "1"
    ).strip().lower() not in {"0", "false", "no"}
    if verify_external:
        snapshot = json.loads((CONTRACTS_DIR / "openapi.json").read_text(encoding="utf-8"))
        assert spec == snapshot
        ws_contract = json.loads((CONTRACTS_DIR / "ws_events.json").read_text(encoding="utf-8"))
        contract_ops = {
            (ep["method"].upper(), ep["path"]) for ep in ws_contract["rest_endpoints"]
        }
        assert live_ops == contract_ops

    schemas = spec["components"]["schemas"]
    assert "ApiErrorResponse" in schemas
    assert "WsEnvelope" in schemas
    assert "WsInboundTelemetry" in schemas
    assert "CatalogContract" in schemas
    for schema_name, schema_obj in schemas.items():
        if schema_name in {"HTTPValidationError", "ValidationError"}:
            continue
        props = schema_obj.get("properties", {})
        for prop_obj in props.values():
            assert prop_obj.get("description")


def test_settings_metrics_history_and_session_roundtrip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        settings_resp = client.get("/api/settings", params={"scenario_id": "sim_lider"})
        assert settings_resp.status_code == 200
        assert settings_resp.json()["shopper_sim_enabled"] is True

        upd_settings = client.put(
            "/api/settings",
            json={
                "scenario_id": "sim_lider",
                "reconciliation_window_seconds": 90,
                "low_confidence_threshold": 0.72,
                "shopper_sim_enabled": False,
            },
        )
        assert upd_settings.status_code == 200
        assert upd_settings.json()["reconciliation_window_seconds"] == 90
        assert upd_settings.json()["shopper_sim_enabled"] is False

        hist_resp = client.get("/api/metrics/history", params={"scenario_id": "sim_lider"})
        assert hist_resp.status_code == 200
        assert len(hist_resp.json()) >= 1

        sess_resp = client.get("/api/session")
        assert sess_resp.status_code == 200
        assert sess_resp.json()["role"] == "SUPERVISOR"

        upd_sess = client.put(
            "/api/session",
            json={
                "operator_name": "Camila Soto",
                "role": "RESTOCKER",
                "store_name": "Sucursal Centro",
                "active": True,
            },
        )
        assert upd_sess.status_code == 200
        assert upd_sess.json()["operator_name"] == "Camila Soto"
        assert upd_sess.json()["role"] == "RESTOCKER"


def test_shelf_removal_and_return_idempotent_roundtrip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        before = client.get("/api/inventory", params={"scenario_id": "sim_lider"}).json()
        target = next(item for item in before if item["observed_shelf_stock"] >= 2)
        sku_id = target["sku_id"]
        initial_shelf = target["observed_shelf_stock"]
        initial_pending = target["pending_removals"]

        rem = client.post(
            "/api/events",
            json={
                "event_id": "evt-return-test-rem-1",
                "scenario_id": "sim_lider",
                "sku_id": sku_id,
                "event_type": "SHELF_REMOVAL",
                "quantity": 2,
                "camera_id": "CAM-01",
            },
        )
        assert rem.status_code == 200
        assert rem.json()["state"]["observed_shelf_stock"] == initial_shelf - 2
        assert rem.json()["state"]["pending_removals"] == initial_pending + 2

        ret_1 = client.post(
            "/api/events",
            json={
                "event_id": "evt-return-test-ret-1",
                "scenario_id": "sim_lider",
                "sku_id": sku_id,
                "event_type": "SHELF_RETURN",
                "quantity": 2,
                "camera_id": "CAM-01",
            },
        )
        assert ret_1.status_code == 200
        assert ret_1.json()["deduplicated"] is False
        assert ret_1.json()["state"]["observed_shelf_stock"] == initial_shelf
        assert ret_1.json()["state"]["pending_removals"] == initial_pending

        ret_dup = client.post(
            "/api/events",
            json={
                "event_id": "evt-return-test-ret-1",
                "scenario_id": "sim_lider",
                "sku_id": sku_id,
                "event_type": "SHELF_RETURN",
                "quantity": 2,
                "camera_id": "CAM-01",
            },
        )
        assert ret_dup.status_code == 200
        assert ret_dup.json()["deduplicated"] is True
        assert ret_dup.json()["state"]["observed_shelf_stock"] == initial_shelf
        assert ret_dup.json()["state"]["pending_removals"] == initial_pending


def test_catalog_endpoint_and_product_image_persistence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    db_path = tmp_path / "catalog_persist.db"
    app = create_app(db_path=db_path, contracts_dir=CONTRACTS_DIR)

    with TestClient(app) as client:
        catalog_resp = client.get("/api/catalog")
        assert catalog_resp.status_code == 200
        catalog = CatalogContract.model_validate(catalog_resp.json())
        assert catalog.store_name == "Cuadra"
        assert len(catalog.products) == 16
        assert len(catalog.causal_links) > 0
        for product in catalog.products:
            assert product.image_url == f"/products/{product.image_slug}.webp"

        new_image_url = "https://cdn.cuadra.cl/pan-completo-custom.webp"
        update_resp = client.put(
            "/api/products/SKU-PAN-COMPLETO/image",
            json={"image_url": new_image_url},
        )
        assert update_resp.status_code == 200
        updated_product = ProductSpec.model_validate(update_resp.json())
        assert updated_product.sku_id == "SKU-PAN-COMPLETO"
        assert updated_product.image_url == new_image_url

        missing_resp = client.put(
            "/api/products/SKU-UNKNOWN-999/image",
            json={"image_url": new_image_url},
        )
        assert missing_resp.status_code == 404
        assert missing_resp.json()["error_code"] == "SKU_NOT_FOUND"

        blank_resp = client.put(
            "/api/products/SKU-PAN-COMPLETO/image",
            json={"image_url": "   "},
        )
        assert blank_resp.status_code == 422
        assert blank_resp.json()["error_code"] == "INVALID_STATE_TRANSITION"

        products_after = [
            ProductSpec.model_validate(item)
            for item in client.get("/api/products").json()
        ]
        assert next(p for p in products_after if p.sku_id == "SKU-PAN-COMPLETO").image_url == (
            new_image_url
        )

        catalog_after = CatalogContract.model_validate(client.get("/api/catalog").json())
        assert next(
            p for p in catalog_after.products if p.sku_id == "SKU-PAN-COMPLETO"
        ).image_url == new_image_url

    restarted_app = create_app(db_path=db_path, contracts_dir=CONTRACTS_DIR)
    with TestClient(restarted_app) as restarted_client:
        restarted_products = [
            ProductSpec.model_validate(item)
            for item in restarted_client.get("/api/products").json()
        ]
        assert next(
            p for p in restarted_products if p.sku_id == "SKU-PAN-COMPLETO"
        ).image_url == new_image_url

        restarted_catalog = CatalogContract.model_validate(
            restarted_client.get("/api/catalog").json()
        )
        assert next(
            p for p in restarted_catalog.products if p.sku_id == "SKU-PAN-COMPLETO"
        ).image_url == new_image_url


def test_cors_security_headers_and_ws_origin_enforcement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GOODSTOCK_CORS_ORIGINS", "https://goodstock.up.railway.app")
    app = create_app(
        db_path=tmp_path / f"sec_{uuid4().hex[:8]}.db",
        contracts_dir=CONTRACTS_DIR,
    )
    with TestClient(app) as client:
        health_resp = client.get("/api/health")
        assert health_resp.status_code == 200
        assert health_resp.headers["x-content-type-options"] == "nosniff"
        assert health_resp.headers["x-frame-options"] == "DENY"
        assert health_resp.headers["referrer-policy"] == "strict-origin-when-cross-origin"
        assert health_resp.headers["cross-origin-resource-policy"] == "same-site"
        assert health_resp.headers["cache-control"] == "no-store"

        allowed_preflight = client.options(
            "/api/health",
            headers={
                "Origin": "https://goodstock.up.railway.app",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert allowed_preflight.status_code == 200
        assert (
            allowed_preflight.headers.get("access-control-allow-origin")
            == "https://goodstock.up.railway.app"
        )

        blocked_preflight = client.options(
            "/api/health",
            headers={
                "Origin": "https://evil.example",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert "access-control-allow-origin" not in blocked_preflight.headers

        with (
            pytest.raises(WebSocketDisconnect),
            client.websocket_connect(
                "/ws/sim_lider",
                headers={"origin": "https://evil.example"},
            ),
        ):
            pass

        with client.websocket_connect(
            "/ws/sim_lider",
            headers={"origin": "https://goodstock.up.railway.app"},
        ) as ws:
            raw = ws.receive_bytes()
            assert len(raw) > 0
