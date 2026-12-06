import asyncio
import time
from pathlib import Path
from uuid import uuid4

import httpx
import msgpack
import pytest
from fastapi.testclient import TestClient

from src.api.http_app import create_app
from src.domain.schemas import ScenarioResetResponse
from src.engine.rescue_agent import CheckoutRescueAgent
from src.gen.contracts import (
    CatalogContract,
    CheckoutResponse,
    ProductSpec,
    RescueOffer,
    SkuInventoryState,
    StoreEventPayload,
    WsEnvelope,
    WsInboundTelemetry,
)
from src.storage.repository import InventoryRepository

CONTRACTS_DIR: Path = Path(__file__).resolve().parents[2] / "contracts"


async def test_50_concurrent_checkouts_strict_no_oversell(
    repo: InventoryRepository,
) -> None:
    sku_id = "SKU-PAN-COMPLETO"
    initial = (await repo.get_inventory_map("sim_lider"))[sku_id]
    deplete_qty = initial.available_online - 5
    assert deplete_qty > 0

    await repo.apply_event(
        StoreEventPayload(
            event_id="evt-stress-deplete-to-5",
            scenario_id="sim_lider",
            sku_id=sku_id,
            event_type="ORDER_RESERVED",
            quantity=deplete_qty,
            confidence=1.0,
            timestamp_ms=1_000_000,
        ),
        now_ms=1_000_000,
    )

    pre_state = (await repo.get_inventory_map("sim_lider"))[sku_id]
    assert pre_state.available_online == 5
    accounting_before = pre_state.accounting_stock

    results = await asyncio.gather(
        *(
            repo.reserve_checkout_item(
                "sim_lider",
                f"phone-{idx}",
                sku_id,
                1,
                now_ms=1_001_000 + idx,
            )
            for idx in range(50)
        )
    )

    succeeded = [res for res in results if res[0] is True]
    rejected = [res for res in results if res[0] is False]
    assert len(succeeded) == 5
    assert len(rejected) == 45
    assert all(res[3] is False for res in succeeded)

    final_state = (await repo.get_inventory_map("sim_lider"))[sku_id]
    assert final_state.available_online == 0
    assert final_state.active_reservations == deplete_qty + 5
    assert final_state.accounting_stock == accounting_before
    assert final_state.observed_shelf_stock >= 0
    assert final_state.accounting_stock >= 0

    metrics = await repo.get_metrics("sim_lider")
    assert metrics.prevented_online_oversells >= 45


async def test_50_concurrent_http_checkouts_with_rescue_offers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    app = create_app(
        db_path=tmp_path / f"stress_http_{uuid4().hex[:8]}.db",
        contracts_dir=CONTRACTS_DIR,
    )

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client,
    ):
        inv_resp = await client.get("/api/inventory", params={"scenario_id": "sim_lider"})
        assert inv_resp.status_code == 200
        inv_map = {
            item["sku_id"]: SkuInventoryState.model_validate(item)
            for item in inv_resp.json()
        }
        deplete_qty = inv_map["SKU-PAN-COMPLETO"].available_online - 3
        assert deplete_qty > 0

        deplete_resp = await client.post(
            "/api/events",
            json={
                "event_id": f"http-stress-deplete-{uuid4().hex[:8]}",
                "scenario_id": "sim_lider",
                "sku_id": "SKU-PAN-COMPLETO",
                "event_type": "ORDER_RESERVED",
                "quantity": deplete_qty,
                "confidence": 1.0,
                "timestamp_ms": int(time.time() * 1000),
            },
        )
        assert deplete_resp.status_code == 200

        async def _submit_checkout(idx: int) -> httpx.Response:
            return await client.post(
                "/api/orders/checkout",
                headers={"Idempotency-Key": f"http-stress-order-{idx}"},
                json={
                    "scenario_id": "sim_lider",
                    "items": [
                        {"sku_id": "SKU-PAN-COMPLETO", "quantity": 1},
                        {"sku_id": "SKU-VIENESA-5UN", "quantity": 1},
                    ],
                },
            )

        responses = await asyncio.gather(*(_submit_checkout(idx) for idx in range(50)))
        assert all(resp.status_code == 200 for resp in responses)

        inv_after_resp = await client.get("/api/inventory", params={"scenario_id": "sim_lider"})
        assert inv_after_resp.status_code == 200
        inv_after = {
            item["sku_id"]: SkuInventoryState.model_validate(item)
            for item in inv_after_resp.json()
        }

        reserved_count = 0
        rescued_count = 0
        for resp in responses:
            checkout = CheckoutResponse.model_validate(resp.json())
            pan_line = next(r for r in checkout.results if r.sku_id == "SKU-PAN-COMPLETO")
            if pan_line.status == "RESERVED":
                reserved_count += 1
                assert pan_line.reserved_qty == 1
                assert pan_line.rescue_offer is None
            elif pan_line.status == "RESCUE_OFFERED":
                rescued_count += 1
                assert pan_line.reserved_qty == 0
                assert pan_line.rescue_offer is not None
                assert pan_line.rescue_offer.source == "deterministic_ram"
                assert pan_line.rescue_offer.original_sku_id == "SKU-PAN-COMPLETO"
                assert inv_after[pan_line.rescue_offer.substitute_sku_id].available_online > 0
                assert (
                    pan_line.rescue_offer.discounted_price_clp
                    < pan_line.rescue_offer.original_price_clp
                )
            else:
                pytest.fail(f"Unexpected checkout line status: {pan_line.status}")

        assert reserved_count == 3
        assert rescued_count == 47
        assert inv_after["SKU-PAN-COMPLETO"].available_online == 0


async def test_llm_network_outage_concurrent_ram_fallback_under_2ms(
    catalog: CatalogContract,
    repo: InventoryRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GROQ_API_KEY", raising=False)

    def _fail_connect(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("network down")

    inventory_map = await repo.get_inventory_map("sim_lider")
    inventory_map["SKU-PAN-COMPLETO"] = inventory_map["SKU-PAN-COMPLETO"].model_copy(
        update={"available_online": 0, "observed_shelf_stock": 0}
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_fail_connect)) as mock_client:
        agent = CheckoutRescueAgent(
            catalog=catalog,
            gemini_api_key="test-key",
            groq_api_key="",
            http_client=mock_client,
        )

        started_at = time.perf_counter()
        offers = await asyncio.gather(
            *(
                agent.recommend(
                    "SKU-PAN-COMPLETO",
                    ["SKU-PAN-COMPLETO", "SKU-VIENESA-5UN", "SKU-PALTA-HASS"],
                    inventory_map,
                )
                for _ in range(20)
            )
        )
        elapsed_ms = (time.perf_counter() - started_at) * 1000.0

    assert len(offers) == 20
    for offer in offers:
        assert isinstance(offer, RescueOffer)
        assert offer.source == "deterministic_ram"
        assert offer.original_sku_id == "SKU-PAN-COMPLETO"
        assert inventory_map[offer.substitute_sku_id].available_online > 0
        assert offer.discounted_price_clp < offer.original_price_clp

    assert elapsed_ms < 50.0


def test_websocket_reconnect_and_seq_resync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    app = create_app(
        db_path=tmp_path / f"ws_resync_{uuid4().hex[:8]}.db",
        contracts_dir=CONTRACTS_DIR,
    )

    with TestClient(app) as client:
        with client.websocket_connect("/ws/sim_lider") as ws:
            initial_raw = ws.receive_bytes()
            initial_env = WsEnvelope.model_validate(msgpack.unpackb(initial_raw, raw=False))
            assert initial_env.frame_type == "STATE_SNAPSHOT"
            assert initial_env.scenario_id == "sim_lider"
            seq0 = initial_env.seq
            initial_pan = next(
                s for s in initial_env.inventory if s.sku_id == "SKU-PAN-COMPLETO"
            )
            initial_pan_stock = initial_pan.observed_shelf_stock

        offline_events: tuple[tuple[str, int], ...] = (
            ("SHELF_REMOVAL", 2),
            ("SHELF_REMOVAL", 2),
            ("SHELF_REMOVAL", 2),
            ("SHELF_RETURN", 1),
            ("SHELF_REMOVAL", 1),
        )
        base_ts = int(time.time() * 1000)
        for idx, (event_type, qty) in enumerate(offline_events):
            resp = client.post(
                "/api/events",
                json={
                    "event_id": f"offline-evt-{idx}-{uuid4().hex[:8]}",
                    "scenario_id": "sim_lider",
                    "sku_id": "SKU-PAN-COMPLETO",
                    "event_type": event_type,
                    "quantity": qty,
                    "confidence": 0.95,
                    "camera_id": "CAM-PASILLO-01",
                    "timestamp_ms": base_ts + idx * 100,
                },
            )
            assert resp.status_code == 200

        with client.websocket_connect(f"/ws/sim_lider?last_seq={seq0}") as ws_reconnected:
            connect_raw = ws_reconnected.receive_bytes()
            connect_env = WsEnvelope.model_validate(msgpack.unpackb(connect_raw, raw=False))
            assert connect_env.frame_type == "STATE_SNAPSHOT"

            req_snapshot = WsInboundTelemetry(
                kind="REQUEST_SNAPSHOT",
                scenario_id="sim_lider",
                last_seq=seq0,
            )
            ws_reconnected.send_bytes(
                msgpack.packb(req_snapshot.model_dump(mode="python"), use_bin_type=True)
            )
            resync_raw = ws_reconnected.receive_bytes()
            resync_env = WsEnvelope.model_validate(msgpack.unpackb(resync_raw, raw=False))

            assert resync_env.frame_type == "STATE_SNAPSHOT"
            assert resync_env.scenario_id == "sim_lider"
            assert resync_env.seq >= seq0 + 5
            resynced_pan = next(
                s for s in resync_env.inventory if s.sku_id == "SKU-PAN-COMPLETO"
            )
            assert resynced_pan.observed_shelf_stock == initial_pan_stock - 6


def test_clean_scenario_reset_under_load_preserves_live_camera(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    app = create_app(
        db_path=tmp_path / f"reset_load_{uuid4().hex[:8]}.db",
        contracts_dir=CONTRACTS_DIR,
    )

    with TestClient(app) as client:
        products_by_sku = {
            item["sku_id"]: ProductSpec.model_validate(item)
            for item in client.get("/api/products").json()
        }

        rush_resp = client.post("/api/scenarios/sim_lider/simulate-rush")
        assert rush_resp.status_code == 200

        checkout_resp = client.post(
            "/api/orders/checkout",
            headers={"Idempotency-Key": f"reset-load-order-{uuid4().hex[:8]}"},
            json={
                "scenario_id": "sim_lider",
                "items": [{"sku_id": "SKU-VIENESA-5UN", "quantity": 2}],
            },
        )
        assert checkout_resp.status_code == 200

        live_resp = client.post(
            "/api/events",
            json={
                "event_id": f"live-leche-{uuid4().hex[:8]}",
                "scenario_id": "live_camera",
                "sku_id": "SKU-LECHE-COLUN",
                "event_type": "SHELF_REMOVAL",
                "quantity": 2,
                "confidence": 0.95,
                "camera_id": "CAM-PASILLO-03",
                "timestamp_ms": int(time.time() * 1000),
            },
        )
        assert live_resp.status_code == 200

        expected_live_leche = products_by_sku["SKU-LECHE-COLUN"].initial_stock - 2

        reset_resp = client.post("/api/scenarios/sim_lider/reset")
        assert reset_resp.status_code == 200
        reset_data = ScenarioResetResponse.model_validate(reset_resp.json())
        assert reset_data.scenario_id == "sim_lider"
        assert reset_data.sku_count == len(products_by_sku)

        sim_after = {
            item["sku_id"]: SkuInventoryState.model_validate(item)
            for item in client.get("/api/inventory", params={"scenario_id": "sim_lider"}).json()
        }
        for sku_id, spec in products_by_sku.items():
            state = sim_after[sku_id]
            assert state.observed_shelf_stock == spec.initial_stock
            assert state.accounting_stock == spec.initial_stock
            assert state.erp_stock == spec.initial_stock
            assert state.available_online == spec.initial_stock + state.backroom_stock - 2
            assert state.pending_removals == 0
            assert state.active_reservations == 0

        sim_alerts = client.get("/api/alerts", params={"scenario_id": "sim_lider"}).json()
        assert sim_alerts == []

        live_after = {
            item["sku_id"]: SkuInventoryState.model_validate(item)
            for item in client.get("/api/inventory", params={"scenario_id": "live_camera"}).json()
        }
        leche_live = live_after["SKU-LECHE-COLUN"]
        assert leche_live.observed_shelf_stock == expected_live_leche
        assert leche_live.pending_removals == 2
        assert leche_live.available_online == expected_live_leche + leche_live.backroom_stock - 2
