import json

from sqlalchemy import select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.domain.exceptions import InvalidStateTransitionError, SkuNotFoundError
from src.gen.contracts import CatalogContract, ProductSpec
from src.storage.models import ProductRow


class CatalogRepository:
    def __init__(self, catalog: CatalogContract) -> None:
        self._catalog: CatalogContract = catalog
        self._catalog_order: tuple[str, ...] = tuple(p.sku_id for p in catalog.products)

    async def seed_products(self, session: AsyncSession, now_ms: int) -> None:
        for product in self._catalog.products:
            resolved_image_url = product.image_url or f"/products/{product.image_slug}.webp"
            stmt = (
                sqlite_insert(ProductRow)
                .values(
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
                .on_conflict_do_nothing(index_elements=[ProductRow.sku_id])
            )
            await session.execute(stmt)

    async def list_products(self, session: AsyncSession) -> list[ProductSpec]:
        result = await session.execute(select(ProductRow))
        by_sku = {row.sku_id: row.to_contract() for row in result.scalars().all()}
        ordered: list[ProductSpec] = []
        seen: set[str] = set()
        for sku_id in self._catalog_order:
            product = by_sku.get(sku_id)
            if product is not None:
                ordered.append(product)
                seen.add(sku_id)
        for sku_id, product in by_sku.items():
            if sku_id not in seen:
                ordered.append(product)
        return ordered

    async def require_product(self, session: AsyncSession, sku_id: str) -> ProductSpec:
        row = await session.get(ProductRow, sku_id)
        if row is None:
            raise SkuNotFoundError(sku_id)
        return row.to_contract()

    async def update_image(
        self,
        session: AsyncSession,
        sku_id: str,
        image_url: str,
        now_ms: int,
    ) -> ProductSpec:
        cleaned_url = image_url.strip()
        if not cleaned_url or len(cleaned_url) > 2048:
            raise InvalidStateTransitionError(
                "La URL de imagen debe tener entre 1 y 2048 caracteres.",
                details={"sku_id": sku_id},
            )
        row = await session.get(ProductRow, sku_id)
        if row is None:
            raise SkuNotFoundError(sku_id)
        await session.execute(
            update(ProductRow)
            .where(ProductRow.sku_id == sku_id)
            .values(image_url=cleaned_url, updated_at_ms=now_ms)
        )
        return row.to_contract().model_copy(update={"image_url": cleaned_url})
