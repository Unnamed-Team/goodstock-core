from pathlib import Path
from uuid import uuid4

import msgpack
import pytest
from fastapi.testclient import TestClient

from src.api.http_app import create_app
from src.config import WORKSPACE_HEADER_NAME, AppSettings
from src.domain.schemas import OperatorSession, StoreSettings, WorkspaceSessionResponse
from src.gen.contracts import CatalogContract, SkuInventoryState, WsEnvelope
from src.storage.repository import InventoryRepository

CONTRACTS_DIR: Path = Path(__file__).resolve().parents[2] / "contracts"


def _make_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    max_workspaces: int = 100,
) -> TestClient:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    settings = AppSettings(
        enable_shopper_sim=False,
        max_workspaces=max_workspaces,
    )
    app = create_app(
        db_path=tmp_path / f"ws_iso_{uuid4().hex[:8]}.db",
        contracts_dir=CONTRACTS_DIR,
        settings=settings,
    )
    return TestClient(app)


def test_workspaces_isolate_inventory_tasks_settings_and_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        ws_a = WorkspaceSessionResponse.model_validate(client.post("/api/workspaces").json())
        ws_b = WorkspaceSessionResponse.model_validate(client.post("/api/workspaces").json())
        assert ws_a.workspace_id != ws_b.workspace_id
        assert ws_a.workspace_id.startswith("ws_")
        assert ws_a.expires_at_ms > ws_a.created_at_ms

        headers_a = {WORKSPACE_HEADER_NAME: ws_a.workspace_id}
        headers_b = {WORKSPACE_HEADER_NAME: ws_b.workspace_id}

        inv_b_before = {
            item.sku_id: item
            for item in (
                SkuInventoryState.model_validate(row)
                for row in client.get("/api/inventory", headers=headers_b).json()
            )
        }

        rush_resp = client.post("/api/scenarios/sim_lider/simulate-rush", headers=headers_a)
        assert rush_resp.status_code == 200

        inv_a_after = {
            item.sku_id: item
            for item in (
                SkuInventoryState.model_validate(row)
                for row in client.get("/api/inventory", headers=headers_a).json()
            )
        }
        inv_b_after = {
            item.sku_id: item
            for item in (
                SkuInventoryState.model_validate(row)
                for row in client.get("/api/inventory", headers=headers_b).json()
            )
        }

        assert (
            inv_a_after["SKU-PAN-COMPLETO"].observed_shelf_stock
            < inv_b_before["SKU-PAN-COMPLETO"].observed_shelf_stock
        )
        assert (
            inv_b_after["SKU-PAN-COMPLETO"].observed_shelf_stock
            == inv_b_before["SKU-PAN-COMPLETO"].observed_shelf_stock
        )

        alerts_a = client.get("/api/alerts", headers=headers_a).json()
        alerts_b = client.get("/api/alerts", headers=headers_b).json()
        assert len(alerts_a) >= 1
        assert len(alerts_b) == 0

        put_settings_resp = client.put(
            "/api/settings",
            headers=headers_a,
            json={
                "scenario_id": "sim_lider",
                "reconciliation_window_seconds": 120,
                "low_confidence_threshold": 0.72,
                "shopper_sim_enabled": False,
            },
        )
        assert put_settings_resp.status_code == 200
        settings_a = StoreSettings.model_validate(
            client.get("/api/settings", headers=headers_a).json()
        )
        settings_b = StoreSettings.model_validate(
            client.get("/api/settings", headers=headers_b).json()
        )
        assert settings_a.reconciliation_window_seconds == 120
        assert settings_a.shopper_sim_enabled is False
        assert settings_b.reconciliation_window_seconds != 120
        assert settings_b.shopper_sim_enabled is True

        put_session_resp = client.put(
            "/api/session",
            headers=headers_a,
            json={
                "operator_name": "Ana Supervisor",
                "role": "RESTOCKER",
                "store_name": "Sucursal Norte",
                "active": True,
            },
        )
        assert put_session_resp.status_code == 200
        session_a = OperatorSession.model_validate(
            client.get("/api/session", headers=headers_a).json()
        )
        session_b = OperatorSession.model_validate(
            client.get("/api/session", headers=headers_b).json()
        )
        assert session_a.operator_name == "Ana Supervisor"
        assert session_b.operator_name == "Operador Turno"


def test_websocket_broadcasts_are_isolated_per_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        ws_a = WorkspaceSessionResponse.model_validate(client.post("/api/workspaces").json())
        ws_b = WorkspaceSessionResponse.model_validate(client.post("/api/workspaces").json())

        with (
            client.websocket_connect(f"/ws/sim_lider?session_id={ws_a.workspace_id}") as sock_a,
            client.websocket_connect(f"/ws/sim_lider?session_id={ws_b.workspace_id}") as sock_b,
        ):
            snap_a = WsEnvelope.model_validate(msgpack.unpackb(sock_a.receive_bytes(), raw=False))
            snap_b = WsEnvelope.model_validate(msgpack.unpackb(sock_b.receive_bytes(), raw=False))
            assert snap_a.frame_type == "STATE_SNAPSHOT"
            assert snap_b.frame_type == "STATE_SNAPSHOT"

            event_resp = client.post(
                "/api/events",
                headers={WORKSPACE_HEADER_NAME: ws_a.workspace_id},
                json={
                    "event_id": f"iso-ev-{uuid4().hex[:8]}",
                    "scenario_id": "sim_lider",
                    "sku_id": "SKU-PAN-COMPLETO",
                    "event_type": "SHELF_REMOVAL",
                    "quantity": 3,
                    "confidence": 0.96,
                    "camera_id": "CAM-PASILLO-01",
                },
            )
            assert event_resp.status_code == 200

            update_a = WsEnvelope.model_validate(
                msgpack.unpackb(sock_a.receive_bytes(), raw=False)
            )
            assert update_a.frame_type == "INVENTORY_UPDATED"
            pan_a = next(i for i in update_a.inventory if i.sku_id == "SKU-PAN-COMPLETO")
            pan_b_initial = next(i for i in snap_b.inventory if i.sku_id == "SKU-PAN-COMPLETO")
            assert pan_a.observed_shelf_stock == pan_b_initial.observed_shelf_stock - 3

            sock_b.send_bytes(
                msgpack.packb(
                    {"kind": "REQUEST_SNAPSHOT", "scenario_id": "sim_lider", "last_seq": 0},
                    use_bin_type=True,
                )
            )
            snap_b_after = WsEnvelope.model_validate(
                msgpack.unpackb(sock_b.receive_bytes(), raw=False)
            )
            assert snap_b_after.frame_type == "STATE_SNAPSHOT"
            pan_b_after = next(i for i in snap_b_after.inventory if i.sku_id == "SKU-PAN-COMPLETO")
            assert pan_b_after.observed_shelf_stock == pan_b_initial.observed_shelf_stock


def test_live_camera_scenario_is_shared_and_invalid_workspace_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        bad_resp = client.get(
            "/api/inventory",
            headers={WORKSPACE_HEADER_NAME: "bad space/id!"},
        )
        assert bad_resp.status_code == 422
        assert bad_resp.json()["error_code"] == "INVALID_WORKSPACE_ID"

        ws_a = WorkspaceSessionResponse.model_validate(client.post("/api/workspaces").json())
        ws_b = WorkspaceSessionResponse.model_validate(client.post("/api/workspaces").json())

        before = {
            item.sku_id: item
            for item in (
                SkuInventoryState.model_validate(row)
                for row in client.get(
                    "/api/inventory",
                    params={"scenario_id": "live_camera"},
                    headers={WORKSPACE_HEADER_NAME: ws_b.workspace_id},
                ).json()
            )
        }
        ev_resp = client.post(
            "/api/events",
            headers={WORKSPACE_HEADER_NAME: ws_a.workspace_id},
            json={
                "event_id": f"cam-shared-{uuid4().hex[:8]}",
                "scenario_id": "live_camera",
                "sku_id": "SKU-PAN-COMPLETO",
                "event_type": "SHELF_REMOVAL",
                "quantity": 2,
                "confidence": 0.95,
                "camera_id": "CAM-LIVE-01",
            },
        )
        assert ev_resp.status_code == 200

        after = {
            item.sku_id: item
            for item in (
                SkuInventoryState.model_validate(row)
                for row in client.get(
                    "/api/inventory",
                    params={"scenario_id": "live_camera"},
                    headers={WORKSPACE_HEADER_NAME: ws_b.workspace_id},
                ).json()
            )
        }
        assert (
            after["SKU-PAN-COMPLETO"].observed_shelf_stock
            == before["SKU-PAN-COMPLETO"].observed_shelf_stock - 2
        )


async def test_workspace_ttl_purge_and_lru_eviction(
    tmp_path: Path,
    catalog: CatalogContract,
) -> None:
    repo = InventoryRepository(
        db_path=tmp_path / "gc_test.db",
        catalog=catalog,
        workspace_ttl_seconds=60,
        max_workspaces=5,
    )
    await repo.initialize()
    try:
        base_ts = 1_700_000_000_000
        created_ids: list[str] = []
        for idx in range(6):
            session, evicted = await repo.create_workspace(
                now_ms=base_ts + idx * 1_000,
                protected_workspace_ids=set(),
            )
            created_ids.append(session.workspace_id)
            if idx < 5:
                assert evicted == []
            else:
                assert evicted == [created_ids[0]]

        protected_id = created_ids[1]
        purged = await repo.purge_expired_workspaces(
            protected_workspace_ids={protected_id},
            now_ms=base_ts + 120_000,
        )
        assert protected_id not in purged
        for expired_id in created_ids[2:]:
            assert expired_id in purged
    finally:
        await repo.close()
