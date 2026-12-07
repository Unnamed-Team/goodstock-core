from sqlalchemy import delete, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import DEFAULT_WORKSPACE_ID
from src.domain.exceptions import ScenarioNotFoundError, SkuNotFoundError
from src.domain.schemas import EventIngestResponse
from src.domain.state_machine import build_initial_inventory_state
from src.gen.contracts import (
    AssignmentStatus,
    MisplacedItem,
    ProductSpec,
    ScenarioId,
    SkuInventoryState,
    Vec3,
)
from src.storage.models import (
    AbMetricsRow,
    AlertRow,
    InventoryStateRow,
    MetricsHistoryRow,
    MisplacedItemRow,
    PendingRemovalLotRow,
    ProcessedEventRow,
    RestockAssignmentRow,
    ScenarioSeqRow,
)


class InventoryStateRepository:
    def __init__(self, catalog_order: tuple[str, ...]) -> None:
        self._catalog_order: tuple[str, ...] = catalog_order

    async def seed_scenario(
        self,
        session: AsyncSession,
        scenario_id: ScenarioId,
        products: list[ProductSpec],
        now_ms: int,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> None:
        await session.execute(
            sqlite_insert(ScenarioSeqRow)
            .values(workspace_id=workspace_id, scenario_id=scenario_id, seq=0)
            .on_conflict_do_nothing(
                index_elements=[ScenarioSeqRow.workspace_id, ScenarioSeqRow.scenario_id]
            )
        )
        for product in products:
            initial_state = build_initial_inventory_state(scenario_id, product, now_ms)
            await session.execute(
                sqlite_insert(InventoryStateRow)
                .values(
                    workspace_id=workspace_id,
                    scenario_id=initial_state.scenario_id,
                    sku_id=initial_state.sku_id,
                    erp_stock=initial_state.erp_stock,
                    accounting_stock=initial_state.accounting_stock,
                    observed_shelf_stock=initial_state.observed_shelf_stock,
                    pending_removals=initial_state.pending_removals,
                    active_cart_qty=initial_state.active_cart_qty,
                    misplaced_qty=initial_state.misplaced_qty,
                    backroom_stock=initial_state.backroom_stock,
                    active_reservations=initial_state.active_reservations,
                    available_online=initial_state.available_online,
                    estimated_cart_stock=initial_state.estimated_cart_stock,
                    stockout_probability=initial_state.stockout_probability,
                    updated_at_ms=initial_state.updated_at_ms,
                )
                .on_conflict_do_nothing(
                    index_elements=[
                        InventoryStateRow.workspace_id,
                        InventoryStateRow.scenario_id,
                        InventoryStateRow.sku_id,
                    ]
                )
            )

    async def get_inventory_map(
        self,
        session: AsyncSession,
        scenario_id: ScenarioId,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> dict[str, SkuInventoryState]:
        result = await session.execute(
            select(InventoryStateRow).where(
                InventoryStateRow.workspace_id == workspace_id,
                InventoryStateRow.scenario_id == scenario_id,
            )
        )
        return {row.sku_id: row.to_contract() for row in result.scalars().all()}

    async def get_inventory(
        self,
        session: AsyncSession,
        scenario_id: ScenarioId,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> list[SkuInventoryState]:
        inv_map = await self.get_inventory_map(session, scenario_id, workspace_id)
        ordered: list[SkuInventoryState] = []
        seen: set[str] = set()
        for sku_id in self._catalog_order:
            state = inv_map.get(sku_id)
            if state is not None:
                ordered.append(state)
                seen.add(sku_id)
        for sku_id, state in inv_map.items():
            if sku_id not in seen:
                ordered.append(state)
        return ordered

    async def load_sku_state(
        self,
        session: AsyncSession,
        scenario_id: ScenarioId,
        sku_id: str,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> SkuInventoryState:
        row = await session.get(InventoryStateRow, (workspace_id, scenario_id, sku_id))
        if row is None:
            raise SkuNotFoundError(sku_id)
        return row.to_contract()

    async def upsert_inventory_state(
        self,
        session: AsyncSession,
        state: SkuInventoryState,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> None:
        stmt = sqlite_insert(InventoryStateRow).values(
            workspace_id=workspace_id,
            scenario_id=state.scenario_id,
            sku_id=state.sku_id,
            erp_stock=state.erp_stock,
            accounting_stock=state.accounting_stock,
            observed_shelf_stock=state.observed_shelf_stock,
            pending_removals=state.pending_removals,
            active_cart_qty=state.active_cart_qty,
            misplaced_qty=state.misplaced_qty,
            backroom_stock=state.backroom_stock,
            active_reservations=state.active_reservations,
            available_online=state.available_online,
            estimated_cart_stock=state.estimated_cart_stock,
            stockout_probability=state.stockout_probability,
            updated_at_ms=state.updated_at_ms,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[
                InventoryStateRow.workspace_id,
                InventoryStateRow.scenario_id,
                InventoryStateRow.sku_id,
            ],
            set_={
                "erp_stock": stmt.excluded.erp_stock,
                "accounting_stock": stmt.excluded.accounting_stock,
                "observed_shelf_stock": stmt.excluded.observed_shelf_stock,
                "pending_removals": stmt.excluded.pending_removals,
                "active_cart_qty": stmt.excluded.active_cart_qty,
                "misplaced_qty": stmt.excluded.misplaced_qty,
                "backroom_stock": stmt.excluded.backroom_stock,
                "active_reservations": stmt.excluded.active_reservations,
                "available_online": stmt.excluded.available_online,
                "estimated_cart_stock": stmt.excluded.estimated_cart_stock,
                "stockout_probability": stmt.excluded.stockout_probability,
                "updated_at_ms": stmt.excluded.updated_at_ms,
            },
        )
        await session.execute(stmt)

    async def get_seq(
        self,
        session: AsyncSession,
        scenario_id: ScenarioId,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> int:
        row = await session.get(ScenarioSeqRow, (workspace_id, scenario_id))
        return row.seq if row is not None else 0

    async def increment_seq(
        self,
        session: AsyncSession,
        scenario_id: ScenarioId,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> int:
        row = await session.get(ScenarioSeqRow, (workspace_id, scenario_id))
        if row is None:
            raise ScenarioNotFoundError(scenario_id)
        next_seq = row.seq + 1
        row.seq = next_seq
        await session.flush()
        return next_seq

    async def get_processed_event(
        self,
        session: AsyncSession,
        event_id: str,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> EventIngestResponse | None:
        row = await session.get(ProcessedEventRow, (workspace_id, event_id))
        if row is None:
            return None
        return EventIngestResponse.model_validate_json(row.response_json)

    async def record_processed_event(
        self,
        session: AsyncSession,
        event_id: str,
        scenario_id: ScenarioId,
        sku_id: str,
        event_type: str,
        quantity: int,
        response: EventIngestResponse,
        now_ms: int,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> None:
        session.add(
            ProcessedEventRow(
                workspace_id=workspace_id,
                event_id=event_id,
                scenario_id=scenario_id,
                sku_id=sku_id,
                event_type=event_type,
                quantity=quantity,
                response_json=response.model_dump_json(),
                created_at_ms=now_ms,
            )
        )

    async def insert_pending_lot(
        self,
        session: AsyncSession,
        lot_id: str,
        scenario_id: ScenarioId,
        sku_id: str,
        remaining_qty: int,
        confidence: float,
        created_at_ms: int,
        expires_at_ms: int,
        cart_id: str | None,
        lot_state: str = "IN_CART",
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> None:
        session.add(
            PendingRemovalLotRow(
                workspace_id=workspace_id,
                lot_id=lot_id,
                scenario_id=scenario_id,
                sku_id=sku_id,
                remaining_qty=remaining_qty,
                confidence=confidence,
                created_at_ms=created_at_ms,
                expires_at_ms=expires_at_ms,
                alerted=0,
                cart_id=cart_id,
                lot_state=lot_state,
            )
        )

    async def consume_pending_lots_fifo(
        self,
        session: AsyncSession,
        scenario_id: ScenarioId,
        sku_id: str,
        quantity: int,
        cart_id: str | None = None,
        lot_state: str = "IN_CART",
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> None:
        if quantity <= 0:
            return
        to_consume = quantity
        if cart_id is not None:
            cart_stmt = (
                select(PendingRemovalLotRow)
                .where(
                    PendingRemovalLotRow.workspace_id == workspace_id,
                    PendingRemovalLotRow.scenario_id == scenario_id,
                    PendingRemovalLotRow.sku_id == sku_id,
                    PendingRemovalLotRow.cart_id == cart_id,
                    PendingRemovalLotRow.lot_state == lot_state,
                    PendingRemovalLotRow.remaining_qty > 0,
                )
                .order_by(
                    PendingRemovalLotRow.created_at_ms.asc(),
                    PendingRemovalLotRow.lot_id.asc(),
                )
            )
            cart_rows = (await session.execute(cart_stmt)).scalars().all()
            for row in cart_rows:
                if to_consume <= 0:
                    break
                take = min(to_consume, row.remaining_qty)
                row.remaining_qty -= take
                to_consume -= take

        if to_consume <= 0:
            return

        stmt = (
            select(PendingRemovalLotRow)
            .where(
                PendingRemovalLotRow.workspace_id == workspace_id,
                PendingRemovalLotRow.scenario_id == scenario_id,
                PendingRemovalLotRow.sku_id == sku_id,
                PendingRemovalLotRow.lot_state == lot_state,
                PendingRemovalLotRow.remaining_qty > 0,
            )
            .order_by(PendingRemovalLotRow.created_at_ms.asc(), PendingRemovalLotRow.lot_id.asc())
        )
        rows = (await session.execute(stmt)).scalars().all()
        for row in rows:
            if to_consume <= 0:
                break
            take = min(to_consume, row.remaining_qty)
            row.remaining_qty -= take
            to_consume -= take

    async def mark_pending_lots_misplaced(
        self,
        session: AsyncSession,
        scenario_id: ScenarioId,
        sku_id: str,
        quantity: int,
        cart_id: str | None,
        now_ms: int,
        expires_at_ms: int,
        drop_id: str,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> None:
        if quantity <= 0:
            return
        await self.consume_pending_lots_fifo(
            session=session,
            scenario_id=scenario_id,
            sku_id=sku_id,
            quantity=quantity,
            cart_id=cart_id,
            lot_state="IN_CART",
            workspace_id=workspace_id,
        )
        await self.insert_pending_lot(
            session=session,
            lot_id=f"lot:misplaced:{drop_id}",
            scenario_id=scenario_id,
            sku_id=sku_id,
            remaining_qty=quantity,
            confidence=0.95,
            created_at_ms=now_ms,
            expires_at_ms=expires_at_ms,
            cart_id=None,
            lot_state="MISPLACED",
            workspace_id=workspace_id,
        )

    async def get_misplaced_items(
        self,
        session: AsyncSession,
        scenario_id: ScenarioId,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> list[MisplacedItem]:
        stmt = (
            select(MisplacedItemRow)
            .where(
                MisplacedItemRow.workspace_id == workspace_id,
                MisplacedItemRow.scenario_id == scenario_id,
                MisplacedItemRow.status != "RECOVERED",
            )
            .order_by(MisplacedItemRow.created_at_ms.asc(), MisplacedItemRow.drop_id.asc())
        )
        rows = (await session.execute(stmt)).scalars().all()
        return [row.to_contract() for row in rows]

    async def mark_misplaced_dispatched(
        self,
        session: AsyncSession,
        scenario_id: ScenarioId,
        drop_id: str,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> MisplacedItem | None:
        stmt = select(MisplacedItemRow).where(
            MisplacedItemRow.workspace_id == workspace_id,
            MisplacedItemRow.scenario_id == scenario_id,
            MisplacedItemRow.drop_id == drop_id,
        )
        row = (await session.execute(stmt)).scalar_one_or_none()
        if row is None or row.status != "MISPLACED":
            return None
        row.status = "RETRIEVAL_DISPATCHED"
        await session.flush()
        return row.to_contract()

    async def record_misplaced_drop(
        self,
        session: AsyncSession,
        drop_id: str,
        scenario_id: ScenarioId,
        product: ProductSpec,
        zone_id: str,
        zone_label: str,
        position: Vec3,
        quantity: int,
        now_ms: int,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> None:
        session.add(
            MisplacedItemRow(
                workspace_id=workspace_id,
                drop_id=drop_id,
                scenario_id=scenario_id,
                sku_id=product.sku_id,
                product_name=product.name,
                home_bay_id=product.bay_id,
                found_zone_id=zone_id,
                found_label=zone_label,
                pos_x=position.x,
                pos_y=position.y,
                pos_z=position.z,
                quantity=quantity,
                status="MISPLACED",
                created_at_ms=now_ms,
                recovered_at_ms=None,
            )
        )

    async def recover_misplaced_drop(
        self,
        session: AsyncSession,
        scenario_id: ScenarioId,
        sku_id: str,
        drop_id: str | None,
        now_ms: int,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> None:
        target_drop_id = drop_id
        if target_drop_id is None:
            stmt = (
                select(MisplacedItemRow.drop_id)
                .where(
                    MisplacedItemRow.workspace_id == workspace_id,
                    MisplacedItemRow.scenario_id == scenario_id,
                    MisplacedItemRow.sku_id == sku_id,
                    MisplacedItemRow.status != "RECOVERED",
                )
                .order_by(MisplacedItemRow.created_at_ms.asc())
                .limit(1)
            )
            target_drop_id = (await session.execute(stmt)).scalar_one_or_none()
        if target_drop_id is not None:
            await session.execute(
                update(MisplacedItemRow)
                .where(
                    MisplacedItemRow.workspace_id == workspace_id,
                    MisplacedItemRow.scenario_id == scenario_id,
                    MisplacedItemRow.drop_id == target_drop_id,
                )
                .values(status="RECOVERED", recovered_at_ms=now_ms)
            )

    async def get_assignments(
        self,
        session: AsyncSession,
        scenario_id: ScenarioId,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> dict[str, tuple[AssignmentStatus, int | None]]:
        rows = (
            await session.execute(
                select(RestockAssignmentRow).where(
                    RestockAssignmentRow.workspace_id == workspace_id,
                    RestockAssignmentRow.scenario_id == scenario_id,
                )
            )
        ).scalars().all()
        return {row.sku_id: (row.to_status(), row.dispatched_at_ms) for row in rows}

    async def get_assignment(
        self,
        session: AsyncSession,
        scenario_id: ScenarioId,
        sku_id: str,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> tuple[AssignmentStatus, int | None] | None:
        row = await session.get(RestockAssignmentRow, (workspace_id, scenario_id, sku_id))
        if row is None:
            return None
        return (row.to_status(), row.dispatched_at_ms)

    async def upsert_assignment(
        self,
        session: AsyncSession,
        scenario_id: ScenarioId,
        sku_id: str,
        status: AssignmentStatus,
        dispatched_at_ms: int | None,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> None:
        stmt = sqlite_insert(RestockAssignmentRow).values(
            workspace_id=workspace_id,
            scenario_id=scenario_id,
            sku_id=sku_id,
            status=status,
            dispatched_at_ms=dispatched_at_ms,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[
                RestockAssignmentRow.workspace_id,
                RestockAssignmentRow.scenario_id,
                RestockAssignmentRow.sku_id,
            ],
            set_={
                "status": stmt.excluded.status,
                "dispatched_at_ms": stmt.excluded.dispatched_at_ms,
            },
        )
        await session.execute(stmt)

    async def update_assignment_status(
        self,
        session: AsyncSession,
        scenario_id: ScenarioId,
        sku_id: str,
        status: AssignmentStatus,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> None:
        if status == "IDLE":
            await self.delete_assignment(session, scenario_id, sku_id, workspace_id)
            return
        await session.execute(
            update(RestockAssignmentRow)
            .where(
                RestockAssignmentRow.workspace_id == workspace_id,
                RestockAssignmentRow.scenario_id == scenario_id,
                RestockAssignmentRow.sku_id == sku_id,
            )
            .values(status=status)
        )

    async def delete_assignment(
        self,
        session: AsyncSession,
        scenario_id: ScenarioId,
        sku_id: str,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> None:
        await session.execute(
            delete(RestockAssignmentRow).where(
                RestockAssignmentRow.workspace_id == workspace_id,
                RestockAssignmentRow.scenario_id == scenario_id,
                RestockAssignmentRow.sku_id == sku_id,
            )
        )

    async def update_projections(
        self,
        session: AsyncSession,
        scenario_id: ScenarioId,
        estimated_carts: dict[str, float],
        stockout_probs: dict[str, float],
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> None:
        rows = (
            await session.execute(
                select(InventoryStateRow).where(
                    InventoryStateRow.workspace_id == workspace_id,
                    InventoryStateRow.scenario_id == scenario_id,
                )
            )
        ).scalars().all()
        for row in rows:
            next_cart = (
                max(0.0, float(estimated_carts[row.sku_id]))
                if row.sku_id in estimated_carts
                else row.estimated_cart_stock
            )
            next_prob = (
                min(1.0, max(0.0, float(stockout_probs[row.sku_id])))
                if row.sku_id in stockout_probs
                else row.stockout_probability
            )
            if (
                next_cart != row.estimated_cart_stock
                or next_prob != row.stockout_probability
            ):
                row.estimated_cart_stock = next_cart
                row.stockout_probability = next_prob

    async def reset_scenario_tables(
        self,
        session: AsyncSession,
        scenario_id: ScenarioId,
        products: list[ProductSpec],
        now_ms: int,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> dict[str, SkuInventoryState]:
        for model in (
            InventoryStateRow,
            ProcessedEventRow,
            PendingRemovalLotRow,
            AlertRow,
            AbMetricsRow,
            RestockAssignmentRow,
            MisplacedItemRow,
            MetricsHistoryRow,
        ):
            await session.execute(
                delete(model).where(
                    model.workspace_id == workspace_id,
                    model.scenario_id == scenario_id,
                )
            )

        session.add(AbMetricsRow(workspace_id=workspace_id, scenario_id=scenario_id))
        seeded_states: dict[str, SkuInventoryState] = {}
        for product in products:
            initial_state = build_initial_inventory_state(scenario_id, product, now_ms)
            await self.upsert_inventory_state(session, initial_state, workspace_id)
            seeded_states[product.sku_id] = initial_state
        return seeded_states

    async def delete_sku_rows(
        self,
        session: AsyncSession,
        scenario_id: ScenarioId,
        sku_id: str,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> None:
        for model in (
            InventoryStateRow,
            ProcessedEventRow,
            PendingRemovalLotRow,
            AlertRow,
            RestockAssignmentRow,
            MisplacedItemRow,
        ):
            await session.execute(
                delete(model).where(
                    model.workspace_id == workspace_id,
                    model.scenario_id == scenario_id,
                    model.sku_id == sku_id,
                )
            )
