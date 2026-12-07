from pathlib import Path
from uuid import uuid4

import msgpack
import pytest
from fastapi.testclient import TestClient

from src.api.http_app import create_app
from src.config import WORKSPACE_HEADER_NAME, AppSettings
from src.domain.schemas import (
    ProductDeleteResponse,
    ProductImageUploadResponse,
    ProductMutationResponse,
    WorkspaceSessionResponse,
)
from src.gen.contracts import (
    CatalogContract,
    ProductSpec,
    RestockTask,
    SkuInventoryState,
    WsEnvelope,
)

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
    *,
    max_image_upload_bytes: int = 2_097_152,
) -> tuple[TestClient, Path]:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    uploads_dir = tmp_path / "uploads"
    settings = AppSettings(
        enable_shopper_sim=False,
        uploads_dir=uploads_dir,
        max_image_upload_bytes=max_image_upload_bytes,
    )
    app = create_app(
        db_path=tmp_path / f"crud_{uuid4().hex[:8]}.db",
        contracts_dir=CONTRACTS_DIR,
        settings=settings,
    )
    return (TestClient(app), uploads_dir)


def test_product_crud_isolated_per_workspace_and_updates_engines(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = _make_client(tmp_path, monkeypatch)
    with client:
        ws_a = WorkspaceSessionResponse.model_validate(client.post("/api/workspaces").json())
        ws_b = WorkspaceSessionResponse.model_validate(client.post("/api/workspaces").json())
        headers_a = {WORKSPACE_HEADER_NAME: ws_a.workspace_id}
        headers_b = {WORKSPACE_HEADER_NAME: ws_b.workspace_id}

        create_resp = client.post(
            "/api/products",
            headers=headers_a,
            json={
                "name": "Queso Gauda Colun 250 g",
                "brand": "Colun",
                "category": "Lácteos",
                "price_clp": 3490,
                "shelf_capacity": 20,
                "initial_stock": 8,
                "backroom_stock": 30,
                "bay_id": "BAY-C1",
                "substitute_sku_ids": ["SKU-LECHE-COLUN"],
                "scenario_id": "sim_lider",
            },
        )
        assert create_resp.status_code == 201
        created = ProductMutationResponse.model_validate(create_resp.json())
        sku_id = created.product.sku_id
        assert sku_id.startswith("SKU-QUESO-GAUDA")
        assert created.product.unit_margin_clp == round(3490 * 0.35)
        assert created.product.aisle == "Pasillo 3 · Lácteos"
        assert created.state.observed_shelf_stock == 8
        assert created.state.backroom_stock == 30

        catalog_a = CatalogContract.model_validate(
            client.get("/api/catalog", headers=headers_a).json()
        )
        catalog_b = CatalogContract.model_validate(
            client.get("/api/catalog", headers=headers_b).json()
        )
        assert any(p.sku_id == sku_id for p in catalog_a.products)
        assert not any(p.sku_id == sku_id for p in catalog_b.products)

        dup_resp = client.post(
            "/api/products",
            headers=headers_a,
            json={
                "sku_id": sku_id,
                "name": "Duplicado",
                "brand": "Colun",
                "category": "Lácteos",
                "price_clp": 1000,
                "shelf_capacity": 10,
                "bay_id": "BAY-C1",
                "scenario_id": "sim_lider",
            },
        )
        assert dup_resp.status_code == 409
        assert dup_resp.json()["error_code"] == "DUPLICATE_SKU"

        tasks_a = [
            RestockTask.model_validate(t)
            for t in client.get("/api/tasks", headers=headers_a).json()
        ]
        assert any(t.sku_id == sku_id and t.units_to_restock == 12 for t in tasks_a)

        update_resp = client.put(
            f"/api/products/{sku_id}",
            headers=headers_a,
            json={
                "name": "Queso Gauda Laminado 250 g",
                "brand": "Colun",
                "category": "Lácteos",
                "price_clp": 3890,
                "unit_margin_clp": 1400,
                "shelf_capacity": 24,
                "bay_id": "BAY-C1",
                "observed_shelf_stock": 20,
                "backroom_stock": 44,
                "substitute_sku_ids": ["SKU-LECHE-COLUN"],
                "image_url": "",
                "scenario_id": "sim_lider",
            },
        )
        assert update_resp.status_code == 200
        updated = ProductMutationResponse.model_validate(update_resp.json())
        assert updated.product.name == "Queso Gauda Laminado 250 g"
        assert updated.product.price_clp == 3890
        assert updated.state.observed_shelf_stock == 20
        assert updated.state.backroom_stock == 44

        inv_a = {
            row.sku_id: row
            for row in (
                SkuInventoryState.model_validate(item)
                for item in client.get("/api/inventory", headers=headers_a).json()
            )
        }
        assert inv_a[sku_id].observed_shelf_stock == 20
        assert inv_a[sku_id].backroom_stock == 44

        del_resp = client.delete(
            f"/api/products/{sku_id}",
            params={"scenario_id": "sim_lider"},
            headers=headers_a,
        )
        assert del_resp.status_code == 200
        deleted = ProductDeleteResponse.model_validate(del_resp.json())
        assert deleted.sku_id == sku_id
        assert deleted.deleted is True

        products_after = [
            ProductSpec.model_validate(p)
            for p in client.get("/api/products", headers=headers_a).json()
        ]
        assert not any(p.sku_id == sku_id for p in products_after)

        client.post("/api/scenarios/sim_lider/reset", headers=headers_a)
        products_after_reset = [
            ProductSpec.model_validate(p)
            for p in client.get("/api/products", headers=headers_a).json()
        ]
        assert len(products_after_reset) == len(catalog_b.products)


def test_empty_catalog_resilience_after_deleting_all_products(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = _make_client(tmp_path, monkeypatch)
    with client:
        ws = WorkspaceSessionResponse.model_validate(client.post("/api/workspaces").json())
        headers = {WORKSPACE_HEADER_NAME: ws.workspace_id}

        products = [
            ProductSpec.model_validate(p)
            for p in client.get("/api/products", headers=headers).json()
        ]
        for product in products:
            resp = client.delete(f"/api/products/{product.sku_id}", headers=headers)
            assert resp.status_code == 200

        assert client.get("/api/products", headers=headers).json() == []
        assert client.get("/api/inventory", headers=headers).json() == []
        assert client.get("/api/tasks", headers=headers).json() == []

        rush_resp = client.post("/api/scenarios/sim_lider/simulate-rush", headers=headers)
        assert rush_resp.status_code == 200
        assert rush_resp.json()["events_applied"] == 0

        reset_resp = client.post("/api/scenarios/sim_lider/reset", headers=headers)
        assert reset_resp.status_code == 200
        assert reset_resp.json()["sku_count"] == len(products)


def test_media_upload_validation_serving_and_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, uploads_dir = _make_client(tmp_path, monkeypatch, max_image_upload_bytes=128_000)
    with client:
        ws = WorkspaceSessionResponse.model_validate(client.post("/api/workspaces").json())
        headers = {WORKSPACE_HEADER_NAME: ws.workspace_id}

        bad_svg = client.post(
            "/api/media/products",
            headers=headers,
            files={"file": ("xss.svg", b"<svg onload=alert(1)></svg>", "image/svg+xml")},
        )
        assert bad_svg.status_code == 422
        assert bad_svg.json()["error_code"] == "INVALID_MEDIA_UPLOAD"

        oversize = client.post(
            "/api/media/products",
            headers=headers,
            files={"file": ("big.png", MINIMAL_PNG_BYTES + b"0" * 130_000, "image/png")},
        )
        assert oversize.status_code == 413
        assert oversize.json()["error_code"] == "INVALID_MEDIA_UPLOAD"

        up1 = client.post(
            "/api/media/products",
            headers=headers,
            files={"file": ("queso.png", MINIMAL_PNG_BYTES, "image/png")},
        )
        assert up1.status_code == 200
        media1 = ProductImageUploadResponse.model_validate(up1.json())
        assert media1.content_type == "image/png"
        assert media1.image_url.startswith(f"/api/media/products/{ws.workspace_id}/")

        serve1 = client.get(media1.image_url)
        assert serve1.status_code == 200
        assert serve1.content == MINIMAL_PNG_BYTES
        assert serve1.headers["x-content-type-options"] == "nosniff"

        traversal = client.get(f"/api/media/products/{ws.workspace_id}/..%2F..%2Fsecret.png")
        assert traversal.status_code == 404

        created = ProductMutationResponse.model_validate(
            client.post(
                "/api/products",
                headers=headers,
                json={
                    "name": "Mantequilla Soprole 250 g",
                    "brand": "Soprole",
                    "category": "Lácteos",
                    "price_clp": 2990,
                    "shelf_capacity": 16,
                    "bay_id": "BAY-C1",
                    "image_url": media1.image_url,
                },
            ).json()
        )
        filename1 = media1.image_url.rsplit("/", 1)[-1]
        file1_path = uploads_dir / "products" / ws.workspace_id / filename1
        assert file1_path.is_file()

        up2 = client.post(
            "/api/media/products",
            headers=headers,
            files={"file": ("queso2.png", MINIMAL_PNG_BYTES, "image/png")},
        )
        media2 = ProductImageUploadResponse.model_validate(up2.json())

        upd = client.put(
            f"/api/products/{created.product.sku_id}",
            headers=headers,
            json={
                "name": "Mantequilla Soprole 250 g",
                "brand": "Soprole",
                "category": "Lácteos",
                "price_clp": 2990,
                "shelf_capacity": 16,
                "bay_id": "BAY-C1",
                "image_url": media2.image_url,
            },
        )
        assert upd.status_code == 200
        assert not file1_path.exists()

        filename2 = media2.image_url.rsplit("/", 1)[-1]
        file2_path = uploads_dir / "products" / ws.workspace_id / filename2
        assert file2_path.is_file()

        del_resp = client.delete(f"/api/products/{created.product.sku_id}", headers=headers)
        assert del_resp.status_code == 200
        assert not file2_path.exists()


def test_catalog_updated_ws_frame_broadcast_on_mutation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = _make_client(tmp_path, monkeypatch)
    with client:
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

            create_resp = client.post(
                "/api/products",
                headers={WORKSPACE_HEADER_NAME: ws_a.workspace_id},
                json={
                    "name": "Yogurt Griego Danone 150 g",
                    "brand": "Danone",
                    "category": "Lácteos",
                    "price_clp": 1190,
                    "shelf_capacity": 18,
                    "bay_id": "BAY-C1",
                },
            )
            assert create_resp.status_code == 201
            created = ProductMutationResponse.model_validate(create_resp.json())

            frame_a = WsEnvelope.model_validate(
                msgpack.unpackb(sock_a.receive_bytes(), raw=False)
            )
            assert frame_a.frame_type == "CATALOG_UPDATED"
            assert any(item.sku_id == created.product.sku_id for item in frame_a.inventory)

            sock_b.send_bytes(
                msgpack.packb(
                    {"kind": "REQUEST_SNAPSHOT", "scenario_id": "sim_lider", "last_seq": 0},
                    use_bin_type=True,
                )
            )
            snap_b2 = WsEnvelope.model_validate(
                msgpack.unpackb(sock_b.receive_bytes(), raw=False)
            )
            assert not any(item.sku_id == created.product.sku_id for item in snap_b2.inventory)
