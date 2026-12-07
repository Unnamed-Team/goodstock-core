import json

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import DEFAULT_WORKSPACE_ID
from src.domain.exceptions import (
    DuplicateSkuError,
    InvalidStateTransitionError,
    SkuNotFoundError,
)
from src.gen.contracts import CatalogContract, ProductSpec
from src.storage.models import ProductRow


class CatalogRepository:
    def __init__(self, catalog: CatalogContract) -> None:
        self._catalog: CatalogContract = catalog
        self._catalog_order: dict[str, int] = {
            product.sku_id: idx for idx, product in enumerate(catalog.products)
        }

    async def seed_products(
        self,
        session: AsyncSession,
        now_ms: int,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> None:
        for product in self._catalog.products:
            resolved_image_url = product.image_url or f"/products/{product.image_slug}.webp"
            stmt = (
                sqlite_insert(ProductRow)
                .values(
                    workspace_id=workspace_id,
                    sku_id=product.sku_id,
                    name=product.name,
                    brand=product.brand,
                    category=product.category,
                    price_clp=product.price_clp,
                    unit_margin_clp=product.unit_margin_clp,
                    shelf_capacity=product.shelf_capacity,
                    initial_stock=product.initial_stock,
                    bay_id=product.bay_id,
                    aisle=product.aisle,
                    aisle_distance_m=product.aisle_distance_m,
                    restock_seconds=product.restock_seconds,
                    hourly_velocity=product.hourly_velocity,
                    substitute_sku_ids_json=json.dumps(product.substitute_sku_ids),
                    image_slug=product.image_slug,
                    image_url=resolved_image_url,
                    updated_at_ms=now_ms,
                )
                .on_conflict_do_nothing(
                    index_elements=[ProductRow.workspace_id, ProductRow.sku_id]
                )
            )
            await session.execute(stmt)

    async def reset_products(
        self,
        session: AsyncSession,
        now_ms: int,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> list[ProductSpec]:
        await session.execute(delete(ProductRow).where(ProductRow.workspace_id == workspace_id))
        await self.seed_products(session, now_ms, workspace_id)
        return await self.list_products(session, workspace_id)

    async def list_products(
        self,
        session: AsyncSession,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> list[ProductSpec]:
        result = await session.execute(
            select(ProductRow).where(ProductRow.workspace_id == workspace_id)
        )
        rows = list(result.scalars().all())
        order_map = self._catalog_order
        fallback_rank = len(order_map)
        rows.sort(
            key=lambda row: (
                0 if row.sku_id in order_map else 1,
                order_map.get(row.sku_id, fallback_rank),
                row.updated_at_ms,
                row.sku_id,
            )
        )
        return [row.to_contract() for row in rows]

    async def require_product(
        self,
        session: AsyncSession,
        sku_id: str,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> ProductSpec:
        row = await session.get(ProductRow, (workspace_id, sku_id))
        if row is None:
            raise SkuNotFoundError(sku_id)
        return row.to_contract()

    async def product_exists(
        self,
        session: AsyncSession,
        sku_id: str,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> bool:
        row = await session.get(ProductRow, (workspace_id, sku_id))
        return row is not None

    async def create_product(
        self,
        session: AsyncSession,
        product: ProductSpec,
        now_ms: int,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> ProductSpec:
        existing = await session.get(ProductRow, (workspace_id, product.sku_id))
        if existing is not None:
            raise DuplicateSkuError(product.sku_id)
        row = ProductRow(
            workspace_id=workspace_id,
            sku_id=product.sku_id,
            name=product.name,
            brand=product.brand,
            category=product.category,
            price_clp=product.price_clp,
            unit_margin_clp=product.unit_margin_clp,
            shelf_capacity=product.shelf_capacity,
            initial_stock=product.initial_stock,
            bay_id=product.bay_id,
            aisle=product.aisle,
            aisle_distance_m=product.aisle_distance_m,
            restock_seconds=product.restock_seconds,
            hourly_velocity=product.hourly_velocity,
            substitute_sku_ids_json=json.dumps(product.substitute_sku_ids),
            image_slug=product.image_slug,
            image_url=product.image_url,
            updated_at_ms=now_ms,
        )
        session.add(row)
        await session.flush()
        return row.to_contract()

    async def update_product(
        self,
        session: AsyncSession,
        sku_id: str,
        product: ProductSpec,
        now_ms: int,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> tuple[ProductSpec, str]:
        row = await session.get(ProductRow, (workspace_id, sku_id))
        if row is None:
            raise SkuNotFoundError(sku_id)
        previous_image_url = row.image_url
        row.name = product.name
        row.brand = product.brand
        row.category = product.category
        row.price_clp = product.price_clp
        row.unit_margin_clp = product.unit_margin_clp
        row.shelf_capacity = product.shelf_capacity
        row.initial_stock = product.initial_stock
        row.bay_id = product.bay_id
        row.aisle = product.aisle
        row.aisle_distance_m = product.aisle_distance_m
        row.restock_seconds = product.restock_seconds
        row.hourly_velocity = product.hourly_velocity
        row.substitute_sku_ids_json = json.dumps(product.substitute_sku_ids)
        row.image_slug = product.image_slug
        row.image_url = product.image_url
        row.updated_at_ms = now_ms
        await session.flush()
        return (row.to_contract(), previous_image_url)

    async def update_image(
        self,
        session: AsyncSession,
        sku_id: str,
        image_url: str,
        now_ms: int,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> ProductSpec:
        cleaned_url = image_url.strip()
        if not cleaned_url or len(cleaned_url) > 2048:
            raise InvalidStateTransitionError(
                "La URL de imagen debe tener entre 1 y 2048 caracteres.",
                details={"sku_id": sku_id},
            )
        row = await session.get(ProductRow, (workspace_id, sku_id))
        if row is None:
            raise SkuNotFoundError(sku_id)
        await session.execute(
            update(ProductRow)
            .where(
                ProductRow.workspace_id == workspace_id,
                ProductRow.sku_id == sku_id,
            )
            .values(image_url=cleaned_url, updated_at_ms=now_ms)
        )
        return row.to_contract().model_copy(update={"image_url": cleaned_url})

    async def delete_product(
        self,
        session: AsyncSession,
        sku_id: str,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> ProductSpec:
        row = await session.get(ProductRow, (workspace_id, sku_id))
        if row is None:
            raise SkuNotFoundError(sku_id)
        deleted_spec = row.to_contract()
        await session.execute(
            delete(ProductRow).where(
                ProductRow.workspace_id == workspace_id,
                ProductRow.sku_id == sku_id,
            )
        )
        other_rows = (
            await session.execute(
                select(ProductRow).where(ProductRow.workspace_id == workspace_id)
            )
        ).scalars().all()
        for other in other_rows:
            raw_subs: object = json.loads(other.substitute_sku_ids_json)
            if isinstance(raw_subs, list) and sku_id in raw_subs:
                filtered = [str(item) for item in raw_subs if str(item) != sku_id]
                other.substitute_sku_ids_json = json.dumps(filtered)
        await session.flush()
        return deleted_spec
