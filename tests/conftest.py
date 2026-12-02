from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from fastapi import FastAPI

from src.api.http_app import create_app
from src.gen.contracts import CatalogContract, StoreAnchorsContract
from src.storage.sqlite_repo import SqliteInventoryRepository

CONTRACTS_DIR = Path(__file__).resolve().parents[2] / "contracts"


@pytest.fixture
def catalog() -> CatalogContract:
    return CatalogContract.model_validate_json(
        (CONTRACTS_DIR / "catalog_lider_demo.json").read_bytes()
    )


@pytest.fixture
def anchors() -> StoreAnchorsContract:
    return StoreAnchorsContract.model_validate_json(
        (CONTRACTS_DIR / "store_anchors_demo.json").read_bytes()
    )


@pytest_asyncio.fixture
async def repo(
    tmp_path: Path,
    catalog: CatalogContract,
) -> AsyncIterator[SqliteInventoryRepository]:
    repository = SqliteInventoryRepository(
        db_path=tmp_path / "test_goodstock.db",
        catalog=catalog,
    )
    await repository.initialize()
    try:
        yield repository
    finally:
        await repository.close()


@pytest.fixture
def app(tmp_path: Path) -> FastAPI:
    return create_app(db_path=tmp_path / "app_test.db")
