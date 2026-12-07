import sqlite3
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from src.api.http_app import create_app
from src.config import WORKSPACE_HEADER_NAME, AppSettings
from src.domain.permissions import CAPABILITIES_BY_STATE
from src.domain.schemas import OperatorSession, WorkspaceSessionResponse

CONTRACTS_DIR: Path = Path(__file__).resolve().parents[2] / "contracts"

MINIMAL_PNG_BYTES: bytes = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xff\xff?\x00\x05\xfe\x02\xfe\xdc\xccY\xe7"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _make_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[TestClient, Path]:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    db_path = tmp_path / f"roles_{uuid4().hex[:8]}.db"
    settings = AppSettings(
        enable_shopper_sim=False,
        uploads_dir=tmp_path / "uploads",
    )
    app = create_app(
        db_path=db_path,
        contracts_dir=CONTRACTS_DIR,
        settings=settings,
    )
    return (TestClient(app), db_path)


def _seed_pending_alert(
    client: TestClient,
    headers: dict[str, str],
    sku_id: str = "SKU-PAN-COMPLETO",
) -> str:
    ev_resp = client.post(
        "/api/events",
        headers=headers,
        json={
            "event_id": f"ev-{uuid4().hex[:10]}",
            "scenario_id": "sim_lider",
            "sku_id": sku_id,
            "event_type": "SHELF_REMOVAL",
            "quantity": 1,
            "confidence": 0.42,
            "camera_id": "CAM-PASILLO-01",
            "timestamp_ms": 1_700_000_000_000,
        },
    )
    assert ev_resp.status_code == 200
    generated = ev_resp.json()["generated_alert"]
    assert generated is not None
    return str(generated["alert_id"])


def test_role_check_constraint_enforced_in_sqlite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, db_path = _make_client(tmp_path, monkeypatch)
    with client:
        res = client.get("/api/session")
        assert res.status_code == 200

    conn = sqlite3.connect(db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO operator_sessions ("
                "workspace_id, session_id, operator_name, role, store_name, active, updated_at_ms"
                ") VALUES ('bad_ws', 'default', 'Test', 'ADMIN', 'Tienda', 1, 1000)"
            )
    finally:
        conn.close()


def test_session_states_and_store_name_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = _make_client(tmp_path, monkeypatch)
    with client:
        ws = WorkspaceSessionResponse.model_validate(client.post("/api/workspaces").json())
        headers = {WORKSPACE_HEADER_NAME: ws.workspace_id}

        initial = OperatorSession.model_validate(client.get("/api/session", headers=headers).json())
        assert initial.role == "SUPERVISOR"
        assert initial.active is True
        assert initial.access_state == "SUPERVISOR_ACTIVE"
        assert initial.capabilities == list(CAPABILITIES_BY_STATE["SUPERVISOR_ACTIVE"])
        original_store = initial.store_name

        restocker_resp = client.put(
            "/api/session",
            headers=headers,
            json={
                "operator_name": "Carlos",
                "role": "RESTOCKER",
                "store_name": "Sucursal Sur",
                "active": True,
            },
        )
        assert restocker_resp.status_code == 200
        restocker = OperatorSession.model_validate(restocker_resp.json())
        assert restocker.access_state == "RESTOCKER_ACTIVE"
        assert restocker.capabilities == ["restock:dispatch", "alerts:confirm_return"]
        assert restocker.store_name == "Sucursal Sur"

        blocked_rename = client.put(
            "/api/session",
            headers=headers,
            json={
                "operator_name": "Carlos",
                "role": "RESTOCKER",
                "store_name": "Sucursal Hackeada",
                "active": True,
            },
        )
        assert blocked_rename.status_code == 200
        preserved = OperatorSession.model_validate(blocked_rename.json())
        assert preserved.store_name == "Sucursal Sur"
        assert preserved.store_name != original_store or preserved.store_name == "Sucursal Sur"

        paused_resp = client.put(
            "/api/session",
            headers=headers,
            json={
                "operator_name": "Carlos",
                "role": "RESTOCKER",
                "store_name": "Otro Nombre",
                "active": False,
            },
        )
        assert paused_resp.status_code == 200
        paused = OperatorSession.model_validate(paused_resp.json())
        assert paused.access_state == "SHIFT_PAUSED"
        assert paused.capabilities == []
        assert paused.store_name == "Sucursal Sur"


def test_restocker_permissions_enforced_across_routers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = _make_client(tmp_path, monkeypatch)
    with client:
        ws_a = WorkspaceSessionResponse.model_validate(client.post("/api/workspaces").json())
        ws_b = WorkspaceSessionResponse.model_validate(client.post("/api/workspaces").json())
        headers_a = {WORKSPACE_HEADER_NAME: ws_a.workspace_id}
        headers_b = {WORKSPACE_HEADER_NAME: ws_b.workspace_id}

        alert_adj = _seed_pending_alert(client, headers_a)
        alert_dismiss = _seed_pending_alert(client, headers_a)
        alert_return = _seed_pending_alert(client, headers_a)

        assert (
            client.put(
                "/api/session",
                headers=headers_a,
                json={
                    "operator_name": "Ana Reponedora",
                    "role": "RESTOCKER",
                    "store_name": "Lider Express",
                    "active": True,
                },
            ).status_code
            == 200
        )

        assert client.get("/api/products", headers=headers_a).status_code == 200
        assert client.get("/api/inventory", headers=headers_a).status_code == 200
        assert client.get("/api/alerts", headers=headers_a).status_code == 200
        assert client.get("/api/settings", headers=headers_a).status_code == 200
        assert client.get("/api/metrics", headers=headers_a).status_code == 200

        dispatch_res = client.post(
            "/api/tasks/SKU-PAN-COMPLETO/dispatch",
            headers=headers_a,
            json={"scenario_id": "sim_lider"},
        )
        assert dispatch_res.status_code == 200
        cancel_res = client.post(
            "/api/tasks/SKU-PAN-COMPLETO/cancel-dispatch",
            headers=headers_a,
            json={"scenario_id": "sim_lider"},
        )
        assert cancel_res.status_code == 200

        return_res = client.post(
            f"/api/alerts/{alert_return}/review",
            headers=headers_a,
            json={"scenario_id": "sim_lider", "action": "MARK_RETURNED", "note": "En pasillo"},
        )
        assert return_res.status_code == 200

        adj_res = client.post(
            f"/api/alerts/{alert_adj}/review",
            headers=headers_a,
            json={"scenario_id": "sim_lider", "action": "APPROVE_ADJUSTMENT", "note": "Merma"},
        )
        assert adj_res.status_code == 403
        assert adj_res.json()["error_code"] == "FORBIDDEN_ROLE_ACTION"

        dismiss_res = client.post(
            f"/api/alerts/{alert_dismiss}/review",
            headers=headers_a,
            json={"scenario_id": "sim_lider", "action": "DISMISS", "note": "Falso positivo"},
        )
        assert dismiss_res.status_code == 403
        assert dismiss_res.json()["error_code"] == "FORBIDDEN_ROLE_ACTION"

        for method, url, kwargs in (
            (
                "POST",
                "/api/products",
                {
                    "json": {
                        "name": "Producto Bloqueado",
                        "brand": "Test",
                        "category": "Lácteos",
                        "price_clp": 1990,
                        "shelf_capacity": 10,
                        "bay_id": "BAY-C1",
                        "scenario_id": "sim_lider",
                    }
                },
            ),
            (
                "PUT",
                "/api/products/SKU-PAN-COMPLETO",
                {
                    "json": {
                        "name": "Editado",
                        "brand": "Ideal",
                        "category": "Panadería",
                        "price_clp": 2500,
                        "shelf_capacity": 20,
                        "bay_id": "BAY-A1",
                        "scenario_id": "sim_lider",
                    }
                },
            ),
            ("DELETE", "/api/products/SKU-PAN-COMPLETO?scenario_id=sim_lider", {}),
            (
                "PUT",
                "/api/products/SKU-PAN-COMPLETO/image?scenario_id=sim_lider",
                {"json": {"image_url": "/products/ideal.webp"}},
            ),
            (
                "POST",
                "/api/media/products",
                {"files": {"file": ("test.png", MINIMAL_PNG_BYTES, "image/png")}},
            ),
            (
                "PUT",
                "/api/settings",
                {
                    "json": {
                        "scenario_id": "sim_lider",
                        "reconciliation_window_seconds": 90,
                        "low_confidence_threshold": 0.6,
                        "shopper_sim_enabled": True,
                    }
                },
            ),
            ("POST", "/api/scenarios/sim_lider/simulate-rush", {}),
            ("POST", "/api/scenarios/sim_lider/reset", {}),
            ("POST", "/api/scenarios/live_camera/reset", {}),
        ):
            response = client.request(method, url, headers=headers_a, **kwargs)
            assert response.status_code == 403, f"{method} {url} -> {response.status_code}"
            assert response.json()["error_code"] == "FORBIDDEN_ROLE_ACTION"

        sup_create = client.post(
            "/api/products",
            headers=headers_b,
            json={
                "name": "Producto Supervisor WS-B",
                "brand": "Colun",
                "category": "Lácteos",
                "price_clp": 2490,
                "shelf_capacity": 12,
                "bay_id": "BAY-C1",
                "scenario_id": "sim_lider",
            },
        )
        assert sup_create.status_code == 201


def test_shift_paused_blocks_all_operator_actions_until_resumed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = _make_client(tmp_path, monkeypatch)
    with client:
        ws = WorkspaceSessionResponse.model_validate(client.post("/api/workspaces").json())
        headers = {WORKSPACE_HEADER_NAME: ws.workspace_id}

        alert_id = _seed_pending_alert(client, headers)

        assert (
            client.put(
                "/api/session",
                headers=headers,
                json={
                    "operator_name": "Supervisor Pausa",
                    "role": "SUPERVISOR",
                    "store_name": "Sala Norte",
                    "active": False,
                },
            ).status_code
            == 200
        )

        paused_dispatch = client.post(
            "/api/tasks/SKU-PAN-COMPLETO/dispatch",
            headers=headers,
            json={"scenario_id": "sim_lider"},
        )
        assert paused_dispatch.status_code == 403
        assert paused_dispatch.json()["details"]["access_state"] == "SHIFT_PAUSED"

        paused_return = client.post(
            f"/api/alerts/{alert_id}/review",
            headers=headers,
            json={"scenario_id": "sim_lider", "action": "MARK_RETURNED", "note": ""},
        )
        assert paused_return.status_code == 403
        assert paused_return.json()["details"]["access_state"] == "SHIFT_PAUSED"

        paused_settings = client.put(
            "/api/settings",
            headers=headers,
            json={
                "scenario_id": "sim_lider",
                "reconciliation_window_seconds": 45,
                "low_confidence_threshold": 0.5,
                "shopper_sim_enabled": False,
            },
        )
        assert paused_settings.status_code == 403

        assert (
            client.put(
                "/api/session",
                headers=headers,
                json={
                    "operator_name": "Supervisor Pausa",
                    "role": "SUPERVISOR",
                    "store_name": "Sala Norte",
                    "active": True,
                },
            ).status_code
            == 200
        )

        resumed_dispatch = client.post(
            "/api/tasks/SKU-PAN-COMPLETO/dispatch",
            headers=headers,
            json={"scenario_id": "sim_lider"},
        )
        assert resumed_dispatch.status_code == 200

        resumed_return = client.post(
            f"/api/alerts/{alert_id}/review",
            headers=headers,
            json={"scenario_id": "sim_lider", "action": "MARK_RETURNED", "note": "Retornado"},
        )
        assert resumed_return.status_code == 200
