import asyncio
import math
import re
import time
import unicodedata
from pathlib import Path
from uuid import uuid4

from sqlalchemy import delete, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import DEFAULT_WORKSPACE_ID, SHARED_LIVE_CAMERA_WORKSPACE_ID
from src.domain.exceptions import InvalidStateTransitionError, ScenarioNotFoundError
from src.domain.schemas import (
    AcceptSubstituteResponse,
    CreateProductRequest,
    EventIngestResponse,
    McpConfigResponse,
    McpTokenRotatedResponse,
    MetricsHistoryPoint,
    OperatorSession,
    ProductDeleteResponse,
    ProductMutationResponse,
    ScenarioResetResponse,
    StoreSettings,
    UpdateMcpConfigRequest,
    UpdateProductRequest,
    UpdateSessionRequest,
    UpdateStoreSettingsRequest,
    WorkspaceSessionResponse,
)
from src.domain.state_machine import (
    apply_human_alert_resolution,
    apply_store_event,
    build_initial_inventory_state,
    compute_available_online,
)
from src.gen.contracts import (
    ABMetrics,
    AcceptSubstituteRequest,
    AlertReviewRequest,
    AssignmentStatus,
    BayAnchor,
    CatalogContract,
    MisplacedItem,
    ProductSpec,
    ReconciliationAlert,
    RestockDispatchResponse,
    ScenarioId,
    SkuInventoryState,
    StoreAnchorsContract,
    StoreEventPayload,
    Vec3,
)
from src.storage.database import DatabaseManager
from src.storage.models import (
    AbMetricsRow,
    AlertRow,
    InventoryStateRow,
    McpWorkspaceConfigRow,
    MetricsHistoryRow,
    MisplacedItemRow,
    OperatorSessionRow,
    PendingRemovalLotRow,
    ProcessedEventRow,
    ProductRow,
    RestockAssignmentRow,
    ScenarioSeqRow,
    StoreSettingsRow,
    WorkspaceRow,
)
from src.storage.repositories.alerts_repo import AlertsRepository
from src.storage.repositories.catalog_repo import CatalogRepository
from src.storage.repositories.inventory_repo import InventoryStateRepository
from src.storage.repositories.mcp_repo import McpRepository
from src.storage.repositories.metrics_repo import MetricsRepository
from src.storage.repositories.settings_repo import SettingsRepository

SCENARIO_IDS: tuple[ScenarioId, ...] = ("sim_lider", "live_camera")
RESERVED_WORKSPACE_IDS: frozenset[str] = frozenset(
    {DEFAULT_WORKSPACE_ID, SHARED_LIVE_CAMERA_WORKSPACE_ID}
)
TOUCH_THROTTLE_MS = 30_000
CUSTOM_SKU_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9_-]{1,63}$")


def _slugify_ascii(raw: str) -> str:
    normalized = unicodedata.normalize("NFKD", raw)
    ascii_only = "".join(ch for ch in normalized if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^A-Za-z0-9]+", "-", ascii_only).strip("-").lower()
    return cleaned or "producto"


def _resolve_sku_id(
    requested_sku: str | None,
    name: str,
    existing_skus: set[str],
) -> str:
    if requested_sku is not None and requested_sku.strip():
        candidate = requested_sku.strip().upper()
        if not CUSTOM_SKU_PATTERN.fullmatch(candidate):
            raise InvalidStateTransitionError(
                "El código SKU debe tener entre 2 y 64 caracteres "
                "alfanuméricos, guiones o guion bajo."
            )
        return candidate

    slug = _slugify_ascii(name).upper()[:28].strip("-") or "PRODUCTO"
    base = slug if slug.startswith("SKU-") else f"SKU-{slug}"
    if base not in existing_skus:
        return base
    suffix = 2
    while f"{base}-{suffix}" in existing_skus:
        suffix += 1
    return f"{base}-{suffix}"


class InventoryRepository:
    def __init__(
        self,
        db_path: Path | str,
        catalog: CatalogContract,
        workspace_ttl_seconds: int = 3600,
        max_workspaces: int = 100,
        anchors: StoreAnchorsContract | None = None,
    ) -> None:
        self._db: DatabaseManager = DatabaseManager(db_path)
        self._catalog: CatalogContract = catalog
        self._anchors: StoreAnchorsContract | None = anchors
        self._bays_by_id: dict[str, BayAnchor] = (
            {bay.bay_id: bay for bay in anchors.bays} if anchors is not None else {}
        )
        self._workspace_ttl_ms: int = max(60, workspace_ttl_seconds) * 1000
        self._max_workspaces: int = max(5, max_workspaces)
        catalog_order = tuple(product.sku_id for product in catalog.products)
        self._catalog_repo: CatalogRepository = CatalogRepository(catalog)
        self._inventory_repo: InventoryStateRepository = InventoryStateRepository(catalog_order)
        self._alerts_repo: AlertsRepository = AlertsRepository()
        self._metrics_repo: MetricsRepository = MetricsRepository()
        self._settings_repo: SettingsRepository = SettingsRepository(catalog)
        self._mcp_repo: McpRepository = McpRepository()
        self._locks: dict[tuple[str, ScenarioId], asyncio.Lock] = {}
        self._write_lock: asyncio.Lock = asyncio.Lock()
        self._seeded_workspaces: set[str] = set()
        self._last_touch_ms: dict[str, int] = {}

    @staticmethod
    def _resolve_now_ms(now_ms: int | None) -> int:
        return now_ms if now_ms is not None else int(time.time() * 1000)

    @staticmethod
    def resolve_workspace_id(workspace_id: str, scenario_id: ScenarioId) -> str:
        if scenario_id == "live_camera":
            return SHARED_LIVE_CAMERA_WORKSPACE_ID
        return workspace_id

    @staticmethod
    def _require_scenario(scenario_id: ScenarioId) -> None:
        if scenario_id not in SCENARIO_IDS:
            raise ScenarioNotFoundError(scenario_id)

    def _lock_for(self, workspace_id: str, scenario_id: ScenarioId) -> asyncio.Lock:
        self._require_scenario(scenario_id)
        key = (workspace_id, scenario_id)
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    def _resolve_bay_fields(
        self,
        bay_id: str,
        aisle: str | None,
        aisle_distance_m: float | None,
    ) -> tuple[str, str, float]:
        cleaned_bay = bay_id.strip()
        bay = self._bays_by_id.get(cleaned_bay)
        if bay is None and self._bays_by_id:
            raise InvalidStateTransitionError(
                f"La ubicación {cleaned_bay} no existe en el plano de la tienda.",
                details={"bay_id": cleaned_bay},
            )
        if bay is not None:
            resolved_aisle = aisle.strip() if aisle and aisle.strip() else bay.aisle
            if aisle_distance_m is not None:
                resolved_dist = round(float(aisle_distance_m), 1)
            elif self._anchors is not None:
                dx = bay.camera_focus.x - self._anchors.backroom_origin.x
                dz = bay.camera_focus.z - self._anchors.backroom_origin.z
                resolved_dist = max(1.0, round(math.hypot(dx, dz), 1))
            else:
                resolved_dist = 15.0
            return (bay.bay_id, resolved_aisle, resolved_dist)

        resolved_aisle = aisle.strip() if aisle and aisle.strip() else "Pasillo 1 · General"
        resolved_dist = max(1.0, round(float(aisle_distance_m or 15.0), 1))
        return (cleaned_bay, resolved_aisle, resolved_dist)

    async def _upsert_workspace_row(
        self,
        session: AsyncSession,
        workspace_id: str,
        now_ms: int,
    ) -> int:
        expires_at_ms = now_ms + self._workspace_ttl_ms
        stmt = sqlite_insert(WorkspaceRow).values(
            workspace_id=workspace_id,
            created_at_ms=now_ms,
            last_seen_at_ms=now_ms,
            expires_at_ms=expires_at_ms,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[WorkspaceRow.workspace_id],
            set_={
                "last_seen_at_ms": stmt.excluded.last_seen_at_ms,
                "expires_at_ms": stmt.excluded.expires_at_ms,
            },
        )
        await session.execute(stmt)
        return expires_at_ms

    async def _seed_workspace_in_session(
        self,
        session: AsyncSession,
        workspace_id: str,
        now_ms: int,
    ) -> int:
        expires_at_ms = await self._upsert_workspace_row(session, workspace_id, now_ms)
        await self._catalog_repo.seed_products(session, now_ms, workspace_id)
        products = await self._catalog_repo.list_products(session, workspace_id)
        target_scenario: ScenarioId = (
            "live_camera" if workspace_id == SHARED_LIVE_CAMERA_WORKSPACE_ID else "sim_lider"
        )
        await self._metrics_repo.seed_scenario(session, target_scenario, workspace_id)
        await self._settings_repo.seed_settings(session, target_scenario, now_ms, workspace_id)
        await self._inventory_repo.seed_scenario(
            session,
            target_scenario,
            products,
            now_ms,
            workspace_id,
        )
        if workspace_id != SHARED_LIVE_CAMERA_WORKSPACE_ID:
            await self._settings_repo.seed_session(session, now_ms, workspace_id)
            await self._mcp_repo.seed_config(session, now_ms, workspace_id)
        return expires_at_ms

    async def _delete_workspace_rows(
        self,
        session: AsyncSession,
        workspace_ids: list[str],
    ) -> None:
        if not workspace_ids:
            return
        for model in (
            InventoryStateRow,
            ProcessedEventRow,
            PendingRemovalLotRow,
            AlertRow,
            AbMetricsRow,
            RestockAssignmentRow,
            MisplacedItemRow,
            MetricsHistoryRow,
            StoreSettingsRow,
            OperatorSessionRow,
            McpWorkspaceConfigRow,
            ScenarioSeqRow,
            ProductRow,
            WorkspaceRow,
        ):
            await session.execute(delete(model).where(model.workspace_id.in_(workspace_ids)))

    def _clear_workspace_memory(self, workspace_ids: list[str]) -> None:
        for workspace_id in workspace_ids:
            self._seeded_workspaces.discard(workspace_id)
            self._last_touch_ms.pop(workspace_id, None)
            for scenario_id in SCENARIO_IDS:
                self._locks.pop((workspace_id, scenario_id), None)

    async def _evict_excess_in_session(
        self,
        session: AsyncSession,
        protected_workspace_ids: set[str],
    ) -> list[str]:
        rows = (
            await session.execute(
                select(WorkspaceRow.workspace_id)
                .where(WorkspaceRow.workspace_id.not_in(RESERVED_WORKSPACE_IDS))
                .order_by(WorkspaceRow.last_seen_at_ms.asc(), WorkspaceRow.workspace_id.asc())
            )
        ).scalars().all()
        overflow = len(rows) - self._max_workspaces
        if overflow <= 0:
            return []
        evict_ids: list[str] = []
        for candidate in rows:
            if candidate in protected_workspace_ids:
                continue
            evict_ids.append(candidate)
            if len(evict_ids) >= overflow:
                break
        if evict_ids:
            await self._delete_workspace_rows(session, evict_ids)
        return evict_ids

    async def initialize(self) -> None:
        await self._db.initialize()
        now_ms = int(time.time() * 1000)
        async with self._write_lock, self._db.new_session() as session, session.begin():
            await self._seed_workspace_in_session(session, DEFAULT_WORKSPACE_ID, now_ms)
            await self._seed_workspace_in_session(
                session,
                SHARED_LIVE_CAMERA_WORKSPACE_ID,
                now_ms,
            )
            self._seeded_workspaces.add(DEFAULT_WORKSPACE_ID)
            self._seeded_workspaces.add(SHARED_LIVE_CAMERA_WORKSPACE_ID)
            self._last_touch_ms[DEFAULT_WORKSPACE_ID] = now_ms
            self._last_touch_ms[SHARED_LIVE_CAMERA_WORKSPACE_ID] = now_ms

    async def close(self) -> None:
        await self._db.close()

    async def create_workspace(
        self,
        now_ms: int | None = None,
        protected_workspace_ids: set[str] | None = None,
    ) -> tuple[WorkspaceSessionResponse, list[str]]:
        ts = self._resolve_now_ms(now_ms)
        workspace_id = f"ws_{uuid4().hex}"
        protected = set(protected_workspace_ids) if protected_workspace_ids is not None else set()
        protected.add(workspace_id)
        async with self._write_lock, self._db.new_session() as session, session.begin():
            expires_at_ms = await self._seed_workspace_in_session(
                session,
                workspace_id,
                ts,
            )
            evicted = await self._evict_excess_in_session(session, protected)
        self._seeded_workspaces.add(workspace_id)
        self._last_touch_ms[workspace_id] = ts
        self._clear_workspace_memory(evicted)
        return (
            WorkspaceSessionResponse(
                workspace_id=workspace_id,
                created_at_ms=ts,
                expires_at_ms=expires_at_ms,
            ),
            evicted,
        )

    async def ensure_workspace(
        self,
        workspace_id: str,
        scenario_id: ScenarioId | None = None,
        now_ms: int | None = None,
        protected_workspace_ids: set[str] | None = None,
    ) -> list[str]:
        effective_ws = (
            self.resolve_workspace_id(workspace_id, scenario_id)
            if scenario_id is not None
            else workspace_id
        )
        ts = self._resolve_now_ms(now_ms)
        if (
            effective_ws in self._seeded_workspaces
            and (ts - self._last_touch_ms.get(effective_ws, 0)) < TOUCH_THROTTLE_MS
        ):
            return []

        protected = set(protected_workspace_ids) if protected_workspace_ids is not None else set()
        protected.add(effective_ws)
        async with self._write_lock, self._db.new_session() as session, session.begin():
            if effective_ws not in self._seeded_workspaces:
                await self._seed_workspace_in_session(session, effective_ws, ts)
                evicted = await self._evict_excess_in_session(session, protected)
            else:
                await self._upsert_workspace_row(session, effective_ws, ts)
                evicted = []
        self._seeded_workspaces.add(effective_ws)
        self._last_touch_ms[effective_ws] = ts
        if evicted:
            self._clear_workspace_memory(evicted)
        return evicted

    async def purge_expired_workspaces(
        self,
        protected_workspace_ids: set[str] | None = None,
        now_ms: int | None = None,
    ) -> list[str]:
        ts = self._resolve_now_ms(now_ms)
        protected = set(RESERVED_WORKSPACE_IDS)
        if protected_workspace_ids is not None:
            protected.update(protected_workspace_ids)
        async with self._write_lock, self._db.new_session() as session, session.begin():
            expired_rows = (
                await session.execute(
                    select(WorkspaceRow.workspace_id).where(WorkspaceRow.expires_at_ms <= ts)
                )
            ).scalars().all()
            to_delete = [ws_id for ws_id in expired_rows if ws_id not in protected]
            if to_delete:
                await self._delete_workspace_rows(session, to_delete)
        if to_delete:
            self._clear_workspace_memory(to_delete)
        return to_delete

    async def list_products(
        self,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
        scenario_id: ScenarioId = "sim_lider",
    ) -> list[ProductSpec]:
        effective_ws = self.resolve_workspace_id(workspace_id, scenario_id)
        async with self._db.new_session() as session:
            return await self._catalog_repo.list_products(session, effective_ws)

    async def create_product(
        self,
        request: CreateProductRequest,
        now_ms: int | None = None,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> ProductMutationResponse:
        effective_ws = self.resolve_workspace_id(workspace_id, request.scenario_id)
        ts = self._resolve_now_ms(now_ms)
        resolved_bay_id, resolved_aisle, resolved_dist = self._resolve_bay_fields(
            request.bay_id,
            request.aisle,
            request.aisle_distance_m,
        )
        cleaned_name = request.name.strip()
        cleaned_brand = request.brand.strip()
        cleaned_category = request.category.strip()
        if not cleaned_name or not cleaned_brand or not cleaned_category:
            raise InvalidStateTransitionError(
                "Nombre, marca y categoría son obligatorios."
            )

        margin_clp = (
            min(request.price_clp, request.unit_margin_clp)
            if request.unit_margin_clp is not None
            else min(request.price_clp, max(1, round(request.price_clp * 0.35)))
        )
        initial_shelf = (
            min(request.shelf_capacity, request.initial_stock)
            if request.initial_stock is not None
            else request.shelf_capacity
        )
        target_backroom = (
            max(0, request.backroom_stock)
            if request.backroom_stock is not None
            else request.shelf_capacity * 2
        )

        async with (
            self._lock_for(effective_ws, request.scenario_id),
            self._write_lock,
            self._db.new_session() as session,
            session.begin(),
        ):
            existing_products = await self._catalog_repo.list_products(session, effective_ws)
            existing_skus = {p.sku_id for p in existing_products}
            resolved_sku = _resolve_sku_id(request.sku_id, cleaned_name, existing_skus)
            valid_subs = list(
                dict.fromkeys(
                    sub.strip()
                    for sub in request.substitute_sku_ids
                    if sub.strip() in existing_skus and sub.strip() != resolved_sku
                )
            )
            spec = ProductSpec(
                sku_id=resolved_sku,
                name=cleaned_name,
                brand=cleaned_brand,
                category=cleaned_category,
                price_clp=request.price_clp,
                unit_margin_clp=margin_clp,
                shelf_capacity=request.shelf_capacity,
                initial_stock=initial_shelf,
                bay_id=resolved_bay_id,
                aisle=resolved_aisle,
                aisle_distance_m=resolved_dist,
                restock_seconds=request.restock_seconds,
                hourly_velocity=round(float(request.hourly_velocity), 2),
                substitute_sku_ids=valid_subs,
                image_slug=_slugify_ascii(cleaned_name),
                image_url=request.image_url.strip(),
            )
            created_product = await self._catalog_repo.create_product(
                session,
                spec,
                ts,
                effective_ws,
            )
            base_state = build_initial_inventory_state(
                request.scenario_id,
                created_product,
                ts,
            )
            next_available = compute_available_online(
                accounting_stock=base_state.accounting_stock,
                observed_shelf_stock=base_state.observed_shelf_stock,
                pending_removals=base_state.pending_removals,
                active_reservations=base_state.active_reservations,
                backroom_stock=target_backroom,
            )
            initial_state = base_state.model_copy(
                update={
                    "backroom_stock": target_backroom,
                    "available_online": next_available,
                }
            )
            await self._inventory_repo.upsert_inventory_state(
                session,
                initial_state,
                effective_ws,
            )
            next_seq = await self._inventory_repo.increment_seq(
                session,
                request.scenario_id,
                effective_ws,
            )
            return ProductMutationResponse(
                product=created_product,
                state=initial_state,
                seq=next_seq,
            )

    async def update_product(
        self,
        sku_id: str,
        request: UpdateProductRequest,
        now_ms: int | None = None,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> tuple[ProductMutationResponse, str | None]:
        effective_ws = self.resolve_workspace_id(workspace_id, request.scenario_id)
        ts = self._resolve_now_ms(now_ms)
        resolved_bay_id, resolved_aisle, resolved_dist = self._resolve_bay_fields(
            request.bay_id,
            request.aisle,
            request.aisle_distance_m,
        )
        cleaned_name = request.name.strip()
        cleaned_brand = request.brand.strip()
        cleaned_category = request.category.strip()
        if not cleaned_name or not cleaned_brand or not cleaned_category:
            raise InvalidStateTransitionError(
                "Nombre, marca y categoría son obligatorios."
            )

        margin_clp = (
            min(request.price_clp, request.unit_margin_clp)
            if request.unit_margin_clp is not None
            else min(request.price_clp, max(1, round(request.price_clp * 0.35)))
        )

        async with (
            self._lock_for(effective_ws, request.scenario_id),
            self._write_lock,
            self._db.new_session() as session,
            session.begin(),
        ):
            existing_products = await self._catalog_repo.list_products(session, effective_ws)
            existing_skus = {p.sku_id for p in existing_products}
            current_product = await self._catalog_repo.require_product(
                session,
                sku_id,
                effective_ws,
            )
            current_state = await self._inventory_repo.load_sku_state(
                session,
                request.scenario_id,
                sku_id,
                effective_ws,
            )
            valid_subs = list(
                dict.fromkeys(
                    sub.strip()
                    for sub in request.substitute_sku_ids
                    if sub.strip() in existing_skus and sub.strip() != sku_id
                )
            )
            next_observed = (
                min(request.shelf_capacity, max(0, request.observed_shelf_stock))
                if request.observed_shelf_stock is not None
                else min(request.shelf_capacity, current_state.observed_shelf_stock)
            )
            next_backroom = (
                max(0, request.backroom_stock)
                if request.backroom_stock is not None
                else current_state.backroom_stock
            )
            delta_observed = next_observed - current_state.observed_shelf_stock
            next_accounting = max(
                current_state.pending_removals,
                current_state.accounting_stock + delta_observed,
            )
            next_erp = max(0, current_state.erp_stock + delta_observed)
            next_available = compute_available_online(
                accounting_stock=next_accounting,
                observed_shelf_stock=next_observed,
                pending_removals=current_state.pending_removals,
                active_reservations=current_state.active_reservations,
                backroom_stock=next_backroom,
            )
            next_prob = (
                1.0
                if next_observed == 0
                else (
                    0.0
                    if current_state.observed_shelf_stock == 0
                    else current_state.stockout_probability
                )
            )
            next_state = current_state.model_copy(
                update={
                    "erp_stock": next_erp,
                    "accounting_stock": next_accounting,
                    "observed_shelf_stock": next_observed,
                    "backroom_stock": next_backroom,
                    "available_online": next_available,
                    "stockout_probability": next_prob,
                    "updated_at_ms": ts,
                }
            )
            next_spec = ProductSpec(
                sku_id=sku_id,
                name=cleaned_name,
                brand=cleaned_brand,
                category=cleaned_category,
                price_clp=request.price_clp,
                unit_margin_clp=margin_clp,
                shelf_capacity=request.shelf_capacity,
                initial_stock=min(request.shelf_capacity, next_observed),
                bay_id=resolved_bay_id,
                aisle=resolved_aisle,
                aisle_distance_m=resolved_dist,
                restock_seconds=request.restock_seconds,
                hourly_velocity=round(float(request.hourly_velocity), 2),
                substitute_sku_ids=valid_subs,
                image_slug=current_product.image_slug or _slugify_ascii(cleaned_name),
                image_url=request.image_url.strip(),
            )
            updated_product, previous_image_url = await self._catalog_repo.update_product(
                session,
                sku_id,
                next_spec,
                ts,
                effective_ws,
            )
            await self._inventory_repo.upsert_inventory_state(
                session,
                next_state,
                effective_ws,
            )
            next_seq = await self._inventory_repo.increment_seq(
                session,
                request.scenario_id,
                effective_ws,
            )
            stale_image = (
                previous_image_url if previous_image_url != updated_product.image_url else None
            )
            return (
                ProductMutationResponse(
                    product=updated_product,
                    state=next_state,
                    seq=next_seq,
                ),
                stale_image,
            )

    async def delete_product(
        self,
        sku_id: str,
        scenario_id: ScenarioId = "sim_lider",
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> tuple[ProductDeleteResponse, ProductSpec]:
        effective_ws = self.resolve_workspace_id(workspace_id, scenario_id)
        async with (
            self._lock_for(effective_ws, scenario_id),
            self._write_lock,
            self._db.new_session() as session,
            session.begin(),
        ):
            deleted_product = await self._catalog_repo.delete_product(
                session,
                sku_id,
                effective_ws,
            )
            await self._inventory_repo.delete_sku_rows(
                session,
                scenario_id,
                sku_id,
                effective_ws,
            )
            next_seq = await self._inventory_repo.increment_seq(
                session,
                scenario_id,
                effective_ws,
            )
            return (
                ProductDeleteResponse(sku_id=sku_id, deleted=True, seq=next_seq),
                deleted_product,
            )

    async def update_product_image(
        self,
        sku_id: str,
        image_url: str,
        now_ms: int | None = None,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
        scenario_id: ScenarioId = "sim_lider",
    ) -> ProductSpec:
        effective_ws = self.resolve_workspace_id(workspace_id, scenario_id)
        ts = self._resolve_now_ms(now_ms)
        async with self._write_lock, self._db.new_session() as session, session.begin():
            return await self._catalog_repo.update_image(
                session,
                sku_id,
                image_url,
                ts,
                effective_ws,
            )

    async def get_inventory(
        self,
        scenario_id: ScenarioId,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> list[SkuInventoryState]:
        self._require_scenario(scenario_id)
        effective_ws = self.resolve_workspace_id(workspace_id, scenario_id)
        async with self._db.new_session() as session:
            return await self._inventory_repo.get_inventory(session, scenario_id, effective_ws)

    async def get_inventory_map(
        self,
        scenario_id: ScenarioId,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> dict[str, SkuInventoryState]:
        self._require_scenario(scenario_id)
        effective_ws = self.resolve_workspace_id(workspace_id, scenario_id)
        async with self._db.new_session() as session:
            return await self._inventory_repo.get_inventory_map(session, scenario_id, effective_ws)

    async def get_alerts(
        self,
        scenario_id: ScenarioId,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> list[ReconciliationAlert]:
        self._require_scenario(scenario_id)
        effective_ws = self.resolve_workspace_id(workspace_id, scenario_id)
        async with self._db.new_session() as session:
            return await self._alerts_repo.list_alerts(session, scenario_id, effective_ws)

    async def get_metrics(
        self,
        scenario_id: ScenarioId,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> ABMetrics:
        self._require_scenario(scenario_id)
        effective_ws = self.resolve_workspace_id(workspace_id, scenario_id)
        async with self._db.new_session() as session:
            return await self._metrics_repo.load_metrics(session, scenario_id, effective_ws)

    async def get_seq(
        self,
        scenario_id: ScenarioId,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> int:
        self._require_scenario(scenario_id)
        effective_ws = self.resolve_workspace_id(workspace_id, scenario_id)
        async with self._db.new_session() as session:
            return await self._inventory_repo.get_seq(session, scenario_id, effective_ws)

    async def get_assignments(
        self,
        scenario_id: ScenarioId,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> dict[str, tuple[AssignmentStatus, int | None]]:
        self._require_scenario(scenario_id)
        effective_ws = self.resolve_workspace_id(workspace_id, scenario_id)
        async with self._db.new_session() as session:
            return await self._inventory_repo.get_assignments(session, scenario_id, effective_ws)

    async def get_misplaced_items(
        self,
        scenario_id: ScenarioId,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> list[MisplacedItem]:
        self._require_scenario(scenario_id)
        effective_ws = self.resolve_workspace_id(workspace_id, scenario_id)
        async with self._db.new_session() as session:
            return await self._inventory_repo.get_misplaced_items(
                session, scenario_id, effective_ws
            )

    async def get_snapshot_bundle(
        self,
        scenario_id: ScenarioId,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> tuple[
        int,
        list[SkuInventoryState],
        list[ReconciliationAlert],
        list[MisplacedItem],
        ABMetrics,
    ]:
        self._require_scenario(scenario_id)
        effective_ws = self.resolve_workspace_id(workspace_id, scenario_id)
        async with self._db.new_session() as session:
            seq = await self._inventory_repo.get_seq(session, scenario_id, effective_ws)
            inventory = await self._inventory_repo.get_inventory(session, scenario_id, effective_ws)
            alerts = await self._alerts_repo.list_alerts(session, scenario_id, effective_ws)
            misplaced = await self._inventory_repo.get_misplaced_items(
                session, scenario_id, effective_ws
            )
            metrics = await self._metrics_repo.load_metrics(session, scenario_id, effective_ws)
            return (seq, inventory, alerts, misplaced, metrics)

    async def mark_misplaced_dispatched(
        self,
        scenario_id: ScenarioId,
        drop_id: str,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> MisplacedItem | None:
        effective_ws = self.resolve_workspace_id(workspace_id, scenario_id)
        async with (
            self._lock_for(effective_ws, scenario_id),
            self._write_lock,
            self._db.new_session() as session,
            session.begin(),
        ):
            return await self._inventory_repo.mark_misplaced_dispatched(
                session, scenario_id, drop_id, effective_ws
            )

    async def apply_event(
        self,
        event: StoreEventPayload,
        now_ms: int | None = None,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> EventIngestResponse:
        effective_ws = self.resolve_workspace_id(workspace_id, event.scenario_id)
        ts = (
            now_ms
            if now_ms is not None
            else (event.timestamp_ms if event.timestamp_ms is not None else int(time.time() * 1000))
        )
        async with (
            self._lock_for(effective_ws, event.scenario_id),
            self._write_lock,
            self._db.new_session() as session,
            session.begin(),
        ):
            existing = await self._inventory_repo.get_processed_event(
                session, event.event_id, effective_ws
            )
            if existing is not None:
                return existing.model_copy(update={"deduplicated": True})

            product = await self._catalog_repo.require_product(
                session, event.sku_id, effective_ws
            )
            current = await self._inventory_repo.load_sku_state(
                session, event.scenario_id, event.sku_id, effective_ws
            )
            scenario_settings = await self._settings_repo.get_settings(
                session, event.scenario_id, effective_ws
            )
            outcome = apply_store_event(
                current=current,
                event=event,
                product=product,
                low_confidence_threshold=scenario_settings.low_confidence_threshold,
                now_ms=ts,
            )
            await self._inventory_repo.upsert_inventory_state(
                session, outcome.next_state, effective_ws
            )

            if outcome.matched_pending_removals > 0:
                consume_state = (
                    "MISPLACED" if event.event_type == "MISPLACED_RECOVERED" else "IN_CART"
                )
                await self._inventory_repo.consume_pending_lots_fifo(
                    session,
                    event.scenario_id,
                    event.sku_id,
                    outcome.matched_pending_removals,
                    cart_id=event.cart_id,
                    lot_state=consume_state,
                    workspace_id=effective_ws,
                )

            if outcome.new_pending_removal_qty > 0:
                expires_at_ms = ts + scenario_settings.reconciliation_window_seconds * 1000
                await self._inventory_repo.insert_pending_lot(
                    session=session,
                    lot_id=f"lot:{event.event_id}",
                    scenario_id=event.scenario_id,
                    sku_id=event.sku_id,
                    remaining_qty=outcome.new_pending_removal_qty,
                    confidence=event.confidence,
                    created_at_ms=ts,
                    expires_at_ms=expires_at_ms,
                    cart_id=event.cart_id,
                    lot_state="IN_CART",
                    workspace_id=effective_ws,
                )

            if event.event_type == "ITEM_MISPLACED":
                drop_id = event.drop_id or f"drop:{uuid4().hex[:10]}"
                expires_at_ms = ts + scenario_settings.reconciliation_window_seconds * 1000
                await self._inventory_repo.mark_pending_lots_misplaced(
                    session=session,
                    scenario_id=event.scenario_id,
                    sku_id=event.sku_id,
                    quantity=event.quantity,
                    cart_id=event.cart_id,
                    now_ms=ts,
                    expires_at_ms=expires_at_ms,
                    drop_id=drop_id,
                    workspace_id=effective_ws,
                )
                pos = event.position or Vec3(x=-1.2, y=0.0, z=3.8)
                zone_id = event.found_zone_id or "DECOR-01"
                zone_label = event.found_label or "Góndola lateral"
                await self._inventory_repo.record_misplaced_drop(
                    session=session,
                    drop_id=drop_id,
                    scenario_id=event.scenario_id,
                    product=product,
                    zone_id=zone_id,
                    zone_label=zone_label,
                    position=pos,
                    quantity=event.quantity,
                    now_ms=ts,
                    workspace_id=effective_ws,
                )
            elif event.event_type == "MISPLACED_RECOVERED":
                await self._inventory_repo.recover_misplaced_drop(
                    session=session,
                    scenario_id=event.scenario_id,
                    sku_id=event.sku_id,
                    drop_id=event.drop_id,
                    now_ms=ts,
                    workspace_id=effective_ws,
                )

            generated_alert: ReconciliationAlert | None = None
            if outcome.alert_spec is not None:
                generated_alert = ReconciliationAlert(
                    alert_id=f"alert:{uuid4().hex[:12]}",
                    scenario_id=event.scenario_id,
                    sku_id=product.sku_id,
                    product_name=product.name,
                    bay_id=product.bay_id,
                    alert_kind=outcome.alert_spec.alert_kind,
                    status="PENDING_REVIEW",
                    quantity=outcome.alert_spec.quantity,
                    confidence=outcome.alert_spec.confidence,
                    message=outcome.alert_spec.message,
                    created_at_ms=ts,
                    resolved_at_ms=None,
                    resolution_note=None,
                )
                await self._alerts_repo.insert_alert(session, generated_alert, effective_ws)

            completed_via_replenish = (
                event.event_type == "SHELF_REPLENISH"
                and outcome.next_state.observed_shelf_stock >= product.shelf_capacity
            )
            if event.event_type in ("RESTOCK_COMPLETED", "SHELF_REPLENISH"):
                existing_assign = await self._inventory_repo.get_assignment(
                    session, event.scenario_id, event.sku_id, effective_ws
                )
                if outcome.next_state.observed_shelf_stock >= product.shelf_capacity:
                    await self._inventory_repo.delete_assignment(
                        session, event.scenario_id, event.sku_id, effective_ws
                    )
                elif (
                    event.event_type == "SHELF_REPLENISH"
                    and existing_assign is not None
                    and existing_assign[0] == "DISPATCHED"
                ):
                    await self._inventory_repo.update_assignment_status(
                        session, event.scenario_id, event.sku_id, "RESTOCKING", effective_ws
                    )

            restock_delta = (
                1 if (event.event_type == "RESTOCK_COMPLETED" or completed_via_replenish) else 0
            )
            blind_delta = outcome.erp_blind_stockout_delta
            if restock_delta > 0 or blind_delta > 0:
                await self._metrics_repo.increment(
                    session,
                    event.scenario_id,
                    workspace_id=effective_ws,
                    completed_restocks=restock_delta,
                    erp_blind_stockouts=blind_delta,
                )

            next_seq = await self._inventory_repo.increment_seq(
                session, event.scenario_id, effective_ws
            )
            response = EventIngestResponse(
                event_id=event.event_id,
                deduplicated=False,
                scenario_id=event.scenario_id,
                seq=next_seq,
                state=outcome.next_state,
                generated_alert=generated_alert,
            )
            await self._inventory_repo.record_processed_event(
                session=session,
                event_id=event.event_id,
                scenario_id=event.scenario_id,
                sku_id=event.sku_id,
                event_type=event.event_type,
                quantity=event.quantity,
                response=response,
                now_ms=ts,
                workspace_id=effective_ws,
            )
            return response

    async def reserve_checkout_item(
        self,
        scenario_id: ScenarioId,
        idempotency_key: str,
        sku_id: str,
        quantity: int,
        now_ms: int | None = None,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> tuple[bool, SkuInventoryState, int, bool]:
        effective_ws = self.resolve_workspace_id(workspace_id, scenario_id)
        ts = self._resolve_now_ms(now_ms)
        event_id = f"checkout:{idempotency_key}:{sku_id}"

        async with (
            self._lock_for(effective_ws, scenario_id),
            self._write_lock,
            self._db.new_session() as session,
            session.begin(),
        ):
            product = await self._catalog_repo.require_product(session, sku_id, effective_ws)
            existing = await self._inventory_repo.get_processed_event(
                session, event_id, effective_ws
            )
            if existing is not None:
                current_state = await self._inventory_repo.load_sku_state(
                    session, scenario_id, sku_id, effective_ws
                )
                current_seq = await self._inventory_repo.get_seq(
                    session, scenario_id, effective_ws
                )
                return (True, current_state, current_seq, True)

            current = await self._inventory_repo.load_sku_state(
                session, scenario_id, sku_id, effective_ws
            )
            if current.available_online >= quantity:
                reserve_event = StoreEventPayload(
                    event_id=event_id,
                    scenario_id=scenario_id,
                    sku_id=sku_id,
                    event_type="ORDER_RESERVED",
                    quantity=quantity,
                    confidence=1.0,
                    timestamp_ms=ts,
                )
                outcome = apply_store_event(
                    current=current,
                    event=reserve_event,
                    product=product,
                    low_confidence_threshold=self._catalog.low_confidence_threshold,
                    now_ms=ts,
                )
                await self._inventory_repo.upsert_inventory_state(
                    session, outcome.next_state, effective_ws
                )
                next_seq = await self._inventory_repo.increment_seq(
                    session, scenario_id, effective_ws
                )
                ingest_response = EventIngestResponse(
                    event_id=event_id,
                    deduplicated=False,
                    scenario_id=scenario_id,
                    seq=next_seq,
                    state=outcome.next_state,
                    generated_alert=None,
                )
                await self._inventory_repo.record_processed_event(
                    session=session,
                    event_id=event_id,
                    scenario_id=scenario_id,
                    sku_id=sku_id,
                    event_type="ORDER_RESERVED",
                    quantity=quantity,
                    response=ingest_response,
                    now_ms=ts,
                    workspace_id=effective_ws,
                )
                return (True, outcome.next_state, next_seq, False)

            if current.erp_stock >= quantity:
                lost_revenue = product.price_clp * quantity
                await self._metrics_repo.increment(
                    session,
                    scenario_id,
                    workspace_id=effective_ws,
                    prevented_online_oversells=1,
                    erp_blind_stockouts=1,
                    erp_lost_revenue_clp=lost_revenue,
                )
            current_seq = await self._inventory_repo.get_seq(session, scenario_id, effective_ws)
            return (False, current, current_seq, False)

    async def record_substitute_accepted(
        self,
        request: AcceptSubstituteRequest,
        now_ms: int | None = None,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> AcceptSubstituteResponse:
        effective_ws = self.resolve_workspace_id(workspace_id, request.scenario_id)
        ts = self._resolve_now_ms(now_ms)
        event_id = f"sub:{request.order_id}:{request.substitute_sku_id}"
        saved_revenue = request.discounted_price_clp * request.quantity

        async with (
            self._lock_for(effective_ws, request.scenario_id),
            self._write_lock,
            self._db.new_session() as session,
            session.begin(),
        ):
            product = await self._catalog_repo.require_product(
                session, request.substitute_sku_id, effective_ws
            )
            existing = await self._inventory_repo.get_processed_event(
                session, event_id, effective_ws
            )
            if existing is not None:
                return AcceptSubstituteResponse(
                    order_id=request.order_id,
                    scenario_id=request.scenario_id,
                    substitute_sku_id=request.substitute_sku_id,
                    reserved_qty=request.quantity,
                    saved_revenue_clp=saved_revenue,
                    seq=existing.seq,
                )

            current = await self._inventory_repo.load_sku_state(
                session,
                request.scenario_id,
                request.substitute_sku_id,
                effective_ws,
            )
            reserve_event = StoreEventPayload(
                event_id=event_id,
                scenario_id=request.scenario_id,
                sku_id=request.substitute_sku_id,
                event_type="ORDER_RESERVED",
                quantity=request.quantity,
                confidence=1.0,
                timestamp_ms=ts,
            )
            outcome = apply_store_event(
                current=current,
                event=reserve_event,
                product=product,
                low_confidence_threshold=self._catalog.low_confidence_threshold,
                now_ms=ts,
            )
            await self._inventory_repo.upsert_inventory_state(
                session, outcome.next_state, effective_ws
            )
            await self._metrics_repo.increment(
                session,
                request.scenario_id,
                workspace_id=effective_ws,
                goodstock_rescued_sales=1,
                goodstock_rescued_revenue_clp=saved_revenue,
            )
            next_seq = await self._inventory_repo.increment_seq(
                session, request.scenario_id, effective_ws
            )
            ingest_response = EventIngestResponse(
                event_id=event_id,
                deduplicated=False,
                scenario_id=request.scenario_id,
                seq=next_seq,
                state=outcome.next_state,
                generated_alert=None,
            )
            await self._inventory_repo.record_processed_event(
                session=session,
                event_id=event_id,
                scenario_id=request.scenario_id,
                sku_id=request.substitute_sku_id,
                event_type="ORDER_RESERVED",
                quantity=request.quantity,
                response=ingest_response,
                now_ms=ts,
                workspace_id=effective_ws,
            )
            return AcceptSubstituteResponse(
                order_id=request.order_id,
                scenario_id=request.scenario_id,
                substitute_sku_id=request.substitute_sku_id,
                reserved_qty=request.quantity,
                saved_revenue_clp=saved_revenue,
                seq=next_seq,
            )

    async def review_alert(
        self,
        alert_id: str,
        request: AlertReviewRequest,
        now_ms: int | None = None,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> tuple[ReconciliationAlert, SkuInventoryState, int]:
        effective_ws = self.resolve_workspace_id(workspace_id, request.scenario_id)
        ts = self._resolve_now_ms(now_ms)
        async with (
            self._lock_for(effective_ws, request.scenario_id),
            self._write_lock,
            self._db.new_session() as session,
            session.begin(),
        ):
            alert_row = await self._alerts_repo.require_alert(
                session, request.scenario_id, alert_id, effective_ws
            )
            alert = alert_row.to_contract()
            product = await self._catalog_repo.require_product(
                session, alert.sku_id, effective_ws
            )
            current = await self._inventory_repo.load_sku_state(
                session, request.scenario_id, alert.sku_id, effective_ws
            )
            next_state, resolved_alert = apply_human_alert_resolution(
                current=current,
                alert=alert,
                action=request.action,
                note=request.note,
                product=product,
                now_ms=ts,
            )
            await self._inventory_repo.upsert_inventory_state(session, next_state, effective_ws)
            pending_reduced = current.pending_removals - next_state.pending_removals
            if pending_reduced > 0:
                await self._inventory_repo.consume_pending_lots_fifo(
                    session,
                    request.scenario_id,
                    alert.sku_id,
                    pending_reduced,
                    workspace_id=effective_ws,
                )
            alert_row.status = resolved_alert.status
            alert_row.resolved_at_ms = resolved_alert.resolved_at_ms
            alert_row.resolution_note = resolved_alert.resolution_note
            next_seq = await self._inventory_repo.increment_seq(
                session, request.scenario_id, effective_ws
            )
            return (resolved_alert, next_state, next_seq)

    async def sweep_expired_removals(
        self,
        scenario_id: ScenarioId,
        now_ms: int | None = None,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> list[ReconciliationAlert]:
        effective_ws = self.resolve_workspace_id(workspace_id, scenario_id)
        ts = self._resolve_now_ms(now_ms)
        async with (
            self._lock_for(effective_ws, scenario_id),
            self._write_lock,
            self._db.new_session() as session,
            session.begin(),
        ):
            products = await self._catalog_repo.list_products(session, effective_ws)
            products_by_sku = {p.sku_id: p for p in products}
            created_alerts = await self._alerts_repo.sweep_expired_lots(
                session=session,
                scenario_id=scenario_id,
                products_by_sku=products_by_sku,
                now_ms=ts,
                workspace_id=effective_ws,
            )
            if not created_alerts:
                return []
            await self._inventory_repo.increment_seq(session, scenario_id, effective_ws)
            return created_alerts

    async def update_engine_projections(
        self,
        scenario_id: ScenarioId,
        estimated_carts: dict[str, float],
        stockout_probs: dict[str, float],
        engine_latency_ms: float,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> None:
        effective_ws = self.resolve_workspace_id(workspace_id, scenario_id)
        async with (
            self._lock_for(effective_ws, scenario_id),
            self._write_lock,
            self._db.new_session() as session,
            session.begin(),
        ):
            await self._inventory_repo.update_projections(
                session=session,
                scenario_id=scenario_id,
                estimated_carts=estimated_carts,
                stockout_probs=stockout_probs,
                workspace_id=effective_ws,
            )
            await self._metrics_repo.update_engine_latency(
                session=session,
                scenario_id=scenario_id,
                engine_latency_ms=engine_latency_ms,
                workspace_id=effective_ws,
            )

    async def reset_scenario(
        self,
        scenario_id: ScenarioId,
        now_ms: int | None = None,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> ScenarioResetResponse:
        effective_ws = self.resolve_workspace_id(workspace_id, scenario_id)
        ts = self._resolve_now_ms(now_ms)
        async with (
            self._lock_for(effective_ws, scenario_id),
            self._write_lock,
            self._db.new_session() as session,
            session.begin(),
        ):
            products = await self._catalog_repo.reset_products(session, ts, effective_ws)
            seeded_states = await self._inventory_repo.reset_scenario_tables(
                session=session,
                scenario_id=scenario_id,
                products=products,
                now_ms=ts,
                workspace_id=effective_ws,
            )
            next_seq = await self._inventory_repo.increment_seq(
                session, scenario_id, effective_ws
            )
            return ScenarioResetResponse(
                scenario_id=scenario_id,
                seq=next_seq,
                sku_count=len(seeded_states),
            )

    async def dispatch_restock(
        self,
        scenario_id: ScenarioId,
        sku_id: str,
        now_ms: int | None = None,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> RestockDispatchResponse:
        effective_ws = self.resolve_workspace_id(workspace_id, scenario_id)
        ts = self._resolve_now_ms(now_ms)
        async with (
            self._lock_for(effective_ws, scenario_id),
            self._write_lock,
            self._db.new_session() as session,
            session.begin(),
        ):
            await self._catalog_repo.require_product(session, sku_id, effective_ws)
            existing = await self._inventory_repo.get_assignment(
                session, scenario_id, sku_id, effective_ws
            )
            if existing is not None and existing[0] != "IDLE":
                current_seq = await self._inventory_repo.get_seq(
                    session, scenario_id, effective_ws
                )
                return RestockDispatchResponse(
                    scenario_id=scenario_id,
                    sku_id=sku_id,
                    assignment_status=existing[0],
                    seq=current_seq,
                )
            await self._inventory_repo.upsert_assignment(
                session=session,
                scenario_id=scenario_id,
                sku_id=sku_id,
                status="DISPATCHED",
                dispatched_at_ms=ts,
                workspace_id=effective_ws,
            )
            next_seq = await self._inventory_repo.increment_seq(
                session, scenario_id, effective_ws
            )
            return RestockDispatchResponse(
                scenario_id=scenario_id,
                sku_id=sku_id,
                assignment_status="DISPATCHED",
                seq=next_seq,
            )

    async def set_assignment_status(
        self,
        scenario_id: ScenarioId,
        sku_id: str,
        status: AssignmentStatus,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> int:
        effective_ws = self.resolve_workspace_id(workspace_id, scenario_id)
        async with (
            self._lock_for(effective_ws, scenario_id),
            self._write_lock,
            self._db.new_session() as session,
            session.begin(),
        ):
            existing = await self._inventory_repo.get_assignment(
                session, scenario_id, sku_id, effective_ws
            )
            if existing is None and status != "IDLE":
                return await self._inventory_repo.get_seq(session, scenario_id, effective_ws)
            await self._inventory_repo.update_assignment_status(
                session, scenario_id, sku_id, status, effective_ws
            )
            return await self._inventory_repo.increment_seq(session, scenario_id, effective_ws)

    async def cancel_restock_dispatch(
        self,
        scenario_id: ScenarioId,
        sku_id: str,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> RestockDispatchResponse:
        effective_ws = self.resolve_workspace_id(workspace_id, scenario_id)
        async with (
            self._lock_for(effective_ws, scenario_id),
            self._write_lock,
            self._db.new_session() as session,
            session.begin(),
        ):
            await self._catalog_repo.require_product(session, sku_id, effective_ws)
            await self._inventory_repo.delete_assignment(
                session, scenario_id, sku_id, effective_ws
            )
            next_seq = await self._inventory_repo.increment_seq(
                session, scenario_id, effective_ws
            )
            return RestockDispatchResponse(
                scenario_id=scenario_id,
                sku_id=sku_id,
                assignment_status="IDLE",
                seq=next_seq,
            )

    async def get_settings(
        self,
        scenario_id: ScenarioId,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> StoreSettings:
        self._require_scenario(scenario_id)
        effective_ws = self.resolve_workspace_id(workspace_id, scenario_id)
        async with self._db.new_session() as session:
            return await self._settings_repo.get_settings(session, scenario_id, effective_ws)

    async def update_settings(
        self,
        request: UpdateStoreSettingsRequest,
        now_ms: int | None = None,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> StoreSettings:
        effective_ws = self.resolve_workspace_id(workspace_id, request.scenario_id)
        ts = self._resolve_now_ms(now_ms)
        async with (
            self._lock_for(effective_ws, request.scenario_id),
            self._write_lock,
            self._db.new_session() as session,
            session.begin(),
        ):
            return await self._settings_repo.update_settings(
                session, request, ts, effective_ws
            )

    async def get_metrics_history(
        self,
        scenario_id: ScenarioId,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> list[MetricsHistoryPoint]:
        self._require_scenario(scenario_id)
        effective_ws = self.resolve_workspace_id(workspace_id, scenario_id)
        async with self._db.new_session() as session:
            return await self._metrics_repo.list_history(session, scenario_id, effective_ws)

    async def record_metrics_snapshot(
        self,
        scenario_id: ScenarioId,
        total_cbar_clp: int,
        now_ms: int | None = None,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> None:
        effective_ws = self.resolve_workspace_id(workspace_id, scenario_id)
        ts = self._resolve_now_ms(now_ms)
        async with (
            self._lock_for(effective_ws, scenario_id),
            self._write_lock,
            self._db.new_session() as session,
            session.begin(),
        ):
            current_seq = await self._inventory_repo.get_seq(session, scenario_id, effective_ws)
            await self._metrics_repo.record_snapshot(
                session=session,
                scenario_id=scenario_id,
                seq=current_seq,
                total_cbar_clp=total_cbar_clp,
                now_ms=ts,
                workspace_id=effective_ws,
            )

    async def get_session(
        self,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> OperatorSession:
        async with self._db.new_session() as session:
            return await self._settings_repo.get_session(session, workspace_id)

    async def update_session(
        self,
        request: UpdateSessionRequest,
        now_ms: int | None = None,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> OperatorSession:
        ts = self._resolve_now_ms(now_ms)
        async with self._write_lock, self._db.new_session() as session, session.begin():
            return await self._settings_repo.update_session(session, request, ts, workspace_id)

    async def get_mcp_config(
        self,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> McpConfigResponse:
        async with self._db.new_session() as session:
            return await self._mcp_repo.get_config(session, workspace_id)

    async def update_mcp_config(
        self,
        request: UpdateMcpConfigRequest,
        now_ms: int | None = None,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> McpConfigResponse:
        ts = self._resolve_now_ms(now_ms)
        async with self._write_lock, self._db.new_session() as session, session.begin():
            return await self._mcp_repo.update_config(session, request, ts, workspace_id)

    async def rotate_mcp_token(
        self,
        now_ms: int | None = None,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> McpTokenRotatedResponse:
        ts = self._resolve_now_ms(now_ms)
        async with self._write_lock, self._db.new_session() as session, session.begin():
            return await self._mcp_repo.rotate_token(session, ts, workspace_id)

    async def revoke_mcp_token(
        self,
        now_ms: int | None = None,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> McpConfigResponse:
        ts = self._resolve_now_ms(now_ms)
        async with self._write_lock, self._db.new_session() as session, session.begin():
            return await self._mcp_repo.revoke_token(session, ts, workspace_id)

    async def authenticate_mcp_token(
        self,
        raw_token: str,
        now_ms: int | None = None,
        *,
        record_usage: bool = False,
    ) -> tuple[str, McpConfigResponse] | None:
        ts = self._resolve_now_ms(now_ms)
        async with self._write_lock, self._db.new_session() as session, session.begin():
            found = await self._mcp_repo.find_by_token(
                session,
                raw_token,
                ts,
                record_usage=record_usage,
            )
            if found is None:
                return None
            found_ws, _config = found
            await self._upsert_workspace_row(session, found_ws, ts)
            self._last_touch_ms[found_ws] = ts
            return found
