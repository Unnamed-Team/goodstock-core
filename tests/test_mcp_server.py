import hashlib
import sqlite3
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from src.api.http_app import create_app
from src.config import WORKSPACE_HEADER_NAME, AppSettings
from src.domain.schemas import (
    McpConfigResponse,
    McpTokenRotatedResponse,
    WorkspaceSessionResponse,
)

CONTRACTS_DIR: Path = Path(__file__).resolve().parents[2] / "contracts"


def _make_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[TestClient, Path]:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    db_path = tmp_path / f"mcp_{uuid4().hex[:8]}.db"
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


def _rpc(
    client: TestClient,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    bearer_token: str | None = None,
    query_token: str | None = None,
    req_id: int = 1,
) -> Any:
    url = "/mcp" if query_token is None else f"/mcp?token={query_token}"
    headers: dict[str, str] = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    if bearer_token is not None:
        headers["Authorization"] = f"Bearer {bearer_token}"
    return client.post(
        url,
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": params if params is not None else {},
        },
    )


def test_mcp_admin_endpoints_require_supervisor_and_hash_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, db_path = _make_client(tmp_path, monkeypatch)
    with client:
        ws = WorkspaceSessionResponse.model_validate(client.post("/api/workspaces").json())
        headers = {WORKSPACE_HEADER_NAME: ws.workspace_id}

        initial = McpConfigResponse.model_validate(
            client.get("/api/mcp/config", headers=headers).json()
        )
        assert initial.enabled is True
        assert initial.has_token is False
        assert initial.permissions.catalog == "read_write"
        assert initial.permissions.allow_catalog_delete is False
        assert initial.permissions.inventory == "read"
        assert initial.permissions.settings == "off"

        rotated = McpTokenRotatedResponse.model_validate(
            client.post("/api/mcp/token", headers=headers).json()
        )
        assert rotated.token.startswith("gsk_")
        assert rotated.config.has_token is True
        assert rotated.config.token_prefix == f"{rotated.token[:12]}..."

        assert (
            client.put(
                "/api/session",
                headers=headers,
                json={
                    "operator_name": "Ana",
                    "role": "RESTOCKER",
                    "store_name": "Tienda",
                    "active": True,
                },
            ).status_code
            == 200
        )

        for method, path, body in (
            ("POST", "/api/mcp/token", None),
            ("DELETE", "/api/mcp/token", None),
            (
                "PUT",
                "/api/mcp/config",
                {
                    "enabled": False,
                    "permissions": initial.permissions.model_dump(mode="json"),
                },
            ),
        ):
            denied = client.request(method, path, headers=headers, json=body)
            assert denied.status_code == 403
            assert denied.json()["error_code"] == "FORBIDDEN_ROLE_ACTION"

    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT token_hash, token_prefix FROM mcp_workspace_configs WHERE workspace_id = ?",
            (ws.workspace_id,),
        ).fetchone()
        assert row is not None
        expected_hash = hashlib.sha256(rotated.token.encode("utf-8")).hexdigest()
        assert row[0] == expected_hash
        assert row[1] == f"{rotated.token[:12]}..."
        assert rotated.token not in str(row)
    finally:
        conn.close()


def test_mcp_auth_bearer_and_direct_link_plus_dynamic_permissions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = _make_client(tmp_path, monkeypatch)
    with client:
        ws_a = WorkspaceSessionResponse.model_validate(client.post("/api/workspaces").json())
        ws_b = WorkspaceSessionResponse.model_validate(client.post("/api/workspaces").json())
        headers_a = {WORKSPACE_HEADER_NAME: ws_a.workspace_id}
        headers_b = {WORKSPACE_HEADER_NAME: ws_b.workspace_id}

        unauth = _rpc(client, "tools/list")
        assert unauth.status_code == 401
        assert unauth.json()["error_code"] == "MCP_UNAUTHORIZED"

        bad = _rpc(client, "tools/list", bearer_token="gsk_invalid_token_value")
        assert bad.status_code == 401

        rotated = McpTokenRotatedResponse.model_validate(
            client.post("/api/mcp/token", headers=headers_a).json()
        )
        token_a = rotated.token

        init_res = _rpc(
            client,
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "pytest-client", "version": "1.0.0"},
            },
            bearer_token=token_a,
            req_id=1,
        )
        assert init_res.status_code == 200
        assert init_res.json()["result"]["serverInfo"]["name"] == "goodstock-mcp"

        tools_res = _rpc(client, "tools/list", bearer_token=token_a, req_id=2)
        assert tools_res.status_code == 200
        tool_names = {t["name"] for t in tools_res.json()["result"]["tools"]}
        assert {
            "list_products",
            "create_product",
            "update_product",
            "get_inventory_snapshot",
            "list_restock_queue",
            "list_alerts",
            "get_store_metrics",
            "get_store_layout",
        }.issubset(tool_names)
        assert "delete_product" not in tool_names
        assert "dispatch_restock" not in tool_names
        assert "adjust_product_stock" not in tool_names
        assert "get_store_settings" not in tool_names

        direct_tools = _rpc(client, "tools/list", query_token=token_a, req_id=3)
        assert direct_tools.status_code == 200
        assert len(direct_tools.json()["result"]["tools"]) == len(tool_names)

        prompts_res = _rpc(client, "prompts/list", bearer_token=token_a, req_id=4)
        assert prompts_res.status_code == 200
        prompt_names = {p["name"] for p in prompts_res.json()["result"]["prompts"]}
        assert prompt_names == {
            "diagnostico_quiebres",
            "auditoria_alertas",
            "resumen_ejecutivo_tienda",
        }

        denied_dispatch = _rpc(
            client,
            "tools/call",
            {
                "name": "dispatch_restock",
                "arguments": {"sku_id": "SKU-PAN-COMPLETO"},
            },
            bearer_token=token_a,
            req_id=5,
        )
        assert denied_dispatch.status_code == 200
        assert denied_dispatch.json()["result"]["isError"] is True

        created_call = _rpc(
            client,
            "tools/call",
            {
                "name": "create_product",
                "arguments": {
                    "name": "Yoghurt Proteína MCP",
                    "brand": "Soprole",
                    "category": "Lácteos",
                    "price_clp": 1890,
                    "shelf_capacity": 16,
                    "initial_stock": 10,
                    "backroom_stock": 20,
                    "bay_id": "BAY-C1",
                },
            },
            bearer_token=token_a,
            req_id=6,
        )
        assert created_call.status_code == 200
        created_result = created_call.json()["result"]
        assert created_result["isError"] is False
        created_sku = created_result["structuredContent"]["product"]["sku_id"]

        prods_a = client.get("/api/products", headers=headers_a).json()
        prods_b = client.get("/api/products", headers=headers_b).json()
        assert any(p["sku_id"] == created_sku for p in prods_a)
        assert not any(p["sku_id"] == created_sku for p in prods_b)

        updated_call = _rpc(
            client,
            "tools/call",
            {
                "name": "update_product",
                "arguments": {"sku_id": created_sku, "price_clp": 2190},
            },
            query_token=token_a,
            req_id=7,
        )
        assert updated_call.status_code == 200
        assert updated_call.json()["result"]["isError"] is False
        assert updated_call.json()["result"]["structuredContent"]["product"]["price_clp"] == 2190

        ev_res = client.post(
            "/api/events",
            headers=headers_a,
            json={
                "event_id": f"mcp-alert-{uuid4().hex[:8]}",
                "scenario_id": "sim_lider",
                "sku_id": created_sku,
                "event_type": "SHELF_REMOVAL",
                "quantity": 1,
                "confidence": 0.41,
                "camera_id": "CAM-PASILLO-03",
                "timestamp_ms": 1_700_000_000_100,
            },
        )
        alert_id = ev_res.json()["generated_alert"]["alert_id"]

        full_perms = rotated.config.permissions.model_dump(mode="json")
        full_perms.update(
            {
                "allow_catalog_delete": True,
                "inventory": "read_write",
                "restock": "read_write",
                "alerts": "read_write",
                "settings": "read_write",
            }
        )
        assert (
            client.put(
                "/api/mcp/config",
                headers=headers_a,
                json={"enabled": True, "permissions": full_perms},
            ).status_code
            == 200
        )

        expanded_tools = _rpc(client, "tools/list", bearer_token=token_a, req_id=8)
        expanded_names = {t["name"] for t in expanded_tools.json()["result"]["tools"]}
        assert {
            "delete_product",
            "adjust_product_stock",
            "dispatch_restock",
            "cancel_restock_dispatch",
            "resolve_alert",
            "get_store_settings",
            "update_store_settings",
        }.issubset(expanded_names)

        adjust_call = _rpc(
            client,
            "tools/call",
            {
                "name": "adjust_product_stock",
                "arguments": {
                    "sku_id": created_sku,
                    "observed_shelf_stock": 4,
                    "backroom_stock": 14,
                },
            },
            bearer_token=token_a,
            req_id=9,
        )
        assert adjust_call.json()["result"]["isError"] is False
        assert adjust_call.json()["result"]["structuredContent"]["state"]["backroom_stock"] == 14

        dispatch_call = _rpc(
            client,
            "tools/call",
            {
                "name": "dispatch_restock",
                "arguments": {"sku_id": created_sku},
            },
            bearer_token=token_a,
            req_id=10,
        )
        assert dispatch_call.json()["result"]["isError"] is False
        assert (
            dispatch_call.json()["result"]["structuredContent"]["assignment_status"]
            == "DISPATCHED"
        )

        resolve_call = _rpc(
            client,
            "tools/call",
            {
                "name": "resolve_alert",
                "arguments": {
                    "alert_id": alert_id,
                    "action": "MARK_RETURNED",
                    "note": "Resuelto vía MCP",
                },
            },
            bearer_token=token_a,
            req_id=11,
        )
        assert resolve_call.json()["result"]["isError"] is False
        assert (
            resolve_call.json()["result"]["structuredContent"]["alert"]["status"]
            == "RETURNED_TO_SHELF"
        )

        delete_call = _rpc(
            client,
            "tools/call",
            {
                "name": "delete_product",
                "arguments": {"sku_id": created_sku},
            },
            bearer_token=token_a,
            req_id=12,
        )
        assert delete_call.json()["result"]["isError"] is False
        assert delete_call.json()["result"]["structuredContent"]["deleted"] is True

        assert (
            client.put(
                "/api/mcp/config",
                headers=headers_a,
                json={"enabled": False, "permissions": full_perms},
            ).status_code
            == 200
        )
        paused_call = _rpc(client, "tools/list", bearer_token=token_a, req_id=13)
        assert paused_call.status_code == 403
        assert paused_call.json()["error_code"] == "MCP_DISABLED"

        config_after = McpConfigResponse.model_validate(
            client.get("/api/mcp/config", headers=headers_a).json()
        )
        assert config_after.total_calls >= 10
        assert config_after.last_used_at_ms is not None

        rotated_second = McpTokenRotatedResponse.model_validate(
            client.post("/api/mcp/token", headers=headers_a).json()
        )
        assert rotated_second.token != token_a
        assert _rpc(client, "tools/list", bearer_token=token_a, req_id=14).status_code == 401
        assert (
            _rpc(client, "tools/list", bearer_token=rotated_second.token, req_id=15).status_code
            == 200
        )

        assert client.delete("/api/mcp/token", headers=headers_a).status_code == 200
        revoked_call = _rpc(client, "tools/list", bearer_token=rotated_second.token, req_id=16)
        assert revoked_call.status_code == 401
