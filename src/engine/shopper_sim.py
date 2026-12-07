import asyncio
import contextlib
import logging
import random
import time
from collections.abc import Awaitable, Callable
from uuid import uuid4

from src.config import DEFAULT_WORKSPACE_ID, SHARED_LIVE_CAMERA_WORKSPACE_ID
from src.domain.exceptions import GoodStockDomainError
from src.gen.contracts import (
    ActiveShopperCart,
    CartLineItem,
    CatalogContract,
    MisplacedItem,
    ProductSpec,
    ScenarioId,
    SkuInventoryState,
    StoreEventPayload,
    Vec3,
    WsEnvelope,
    WsFrameType,
)
from src.storage.repository import InventoryRepository

logger = logging.getLogger(__name__)

SCENARIO_IDS: tuple[ScenarioId, ...] = ("sim_lider", "live_camera")
SIM_SHOPPER_COUNT = 3
MAX_CART_UNITS = 6
CHECKOUT_TARGET = Vec3(x=7.4, y=0.0, z=1.8)
MISPLACED_DROP_SPOTS: tuple[tuple[str, str, Vec3], ...] = (
    ("DECOR-IZQ-EST-N", "Estante lateral izquierdo · Balda media", Vec3(x=-4.96, y=0.75, z=3.25)),
    ("DECOR-IZQ-EST-S", "Estante lateral izquierdo · Balda media", Vec3(x=-4.96, y=0.75, z=4.35)),
    ("DECOR-IZQ-OES", "Estante lateral izquierdo · Cara oeste", Vec3(x=-5.44, y=0.75, z=3.80)),
    ("DECOR-CEN-EST-N", "Estante lateral central · Balda media", Vec3(x=-0.96, y=0.75, z=3.25)),
    ("DECOR-CEN-EST-S", "Estante lateral central · Balda media", Vec3(x=-0.96, y=0.75, z=4.35)),
    ("DECOR-CEN-OES", "Estante lateral central · Cara oeste", Vec3(x=-1.44, y=0.75, z=3.80)),
)


def _now_ms() -> int:
    return int(time.time() * 1000)


class ShopperSimulator:
    def __init__(
        self,
        catalog: CatalogContract,
        repo: InventoryRepository,
        bay_to_camera: dict[str, str],
        recompute_and_broadcast: Callable[
            [str, ScenarioId, WsFrameType, str | None], Awaitable[None]
        ],
        enabled: bool,
    ) -> None:
        self._catalog: CatalogContract = catalog
        self._repo: InventoryRepository = repo
        self._bay_to_camera: dict[str, str] = bay_to_camera
        self._recompute_and_broadcast: Callable[
            [str, ScenarioId, WsFrameType, str | None], Awaitable[None]
        ] = recompute_and_broadcast
        self.enabled: bool = enabled
        self.active_carts: dict[tuple[str, ScenarioId], list[ActiveShopperCart]] = {}
        self.restock_workers: dict[tuple[str, ScenarioId, str], asyncio.Task[None]] = {}
        self.misplaced_workers: dict[tuple[str, ScenarioId, str], asyncio.Task[None]] = {}
        self._rngs: dict[str, random.Random] = {}
        self._shopper_targets: dict[str, dict[str, int]] = {}
        self._slot_cursors: dict[str, int] = {}

    @staticmethod
    def _initial_sim_carts() -> list[ActiveShopperCart]:
        return [
            ActiveShopperCart(
                cart_id=f"cart-sim-{slot + 1}",
                shopper_slot=slot,
                phase="BROWSING",
                max_capacity=MAX_CART_UNITS,
                total_units=0,
                items=[],
                target_sku_id=None,
                target_position=None,
            )
            for slot in range(SIM_SHOPPER_COUNT)
        ]

    def get_active_carts(
        self,
        scenario_id: ScenarioId,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> list[ActiveShopperCart]:
        if scenario_id != "sim_lider":
            return []
        key = (workspace_id, scenario_id)
        carts = self.active_carts.get(key)
        if carts is None:
            carts = self._initial_sim_carts()
            self.active_carts[key] = carts
        return list(carts)

    def reset_carts(
        self,
        scenario_id: ScenarioId,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> None:
        key = (workspace_id, scenario_id)
        self.active_carts[key] = self._initial_sim_carts() if scenario_id == "sim_lider" else []
        if scenario_id == "sim_lider":
            self._slot_cursors[workspace_id] = 0

    def remove_sku_from_carts(
        self,
        scenario_id: ScenarioId,
        sku_id: str,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> None:
        key = (workspace_id, scenario_id)
        carts = self.active_carts.get(key)
        if not carts:
            return
        for idx, cart in enumerate(carts):
            filtered_items = [line for line in cart.items if line.sku_id != sku_id]
            next_target = None if cart.target_sku_id == sku_id else cart.target_sku_id
            if len(filtered_items) == len(cart.items) and next_target == cart.target_sku_id:
                continue
            next_total = sum(line.quantity for line in filtered_items)
            next_phase = (
                "BROWSING" if next_total == 0 and cart.phase == "CHECKOUT" else cart.phase
            )
            carts[idx] = cart.model_copy(
                update={
                    "items": filtered_items,
                    "total_units": next_total,
                    "target_sku_id": next_target,
                    "phase": next_phase,
                }
            )

    def schedule_restock_worker(
        self,
        scenario_id: ScenarioId,
        sku_id: str,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> None:
        if scenario_id != "sim_lider" or not self.enabled:
            return
        key = (workspace_id, scenario_id, sku_id)
        existing_worker = self.restock_workers.get(key)
        if existing_worker is None or existing_worker.done():
            self.restock_workers[key] = asyncio.create_task(
                self._run_restock_worker(workspace_id, scenario_id, sku_id)
            )

    async def cancel_restock_worker(
        self,
        scenario_id: ScenarioId,
        sku_id: str,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> None:
        key = (workspace_id, scenario_id, sku_id)
        worker = self.restock_workers.pop(key, None)
        if worker is not None and not worker.done():
            worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await worker

    async def cancel_scenario_workers(
        self,
        scenario_id: ScenarioId,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> None:
        for key in list(self.restock_workers.keys()):
            if key[0] == workspace_id and key[1] == scenario_id:
                await self.cancel_restock_worker(scenario_id, key[2], workspace_id)
        for key in list(self.misplaced_workers.keys()):
            if key[0] == workspace_id and key[1] == scenario_id:
                worker = self.misplaced_workers.pop(key, None)
                if worker is not None and not worker.done():
                    worker.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await worker

    async def evict_workspace(self, workspace_id: str) -> None:
        for scenario_id in SCENARIO_IDS:
            await self.cancel_scenario_workers(scenario_id, workspace_id)
            self.active_carts.pop((workspace_id, scenario_id), None)
        self._rngs.pop(workspace_id, None)
        self._shopper_targets.pop(workspace_id, None)
        self._slot_cursors.pop(workspace_id, None)

    async def stop_all_workers(self) -> None:
        for worker in list(self.restock_workers.values()):
            worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await worker
        self.restock_workers.clear()
        for worker in list(self.misplaced_workers.values()):
            worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await worker
        self.misplaced_workers.clear()

    async def _run_restock_worker(
        self,
        workspace_id: str,
        scenario_id: ScenarioId,
        sku_id: str,
    ) -> None:
        key = (workspace_id, scenario_id, sku_id)
        products = await self._repo.list_products(workspace_id, scenario_id)
        product = next((item for item in products if item.sku_id == sku_id), None)
        if product is None:
            return
        walk_seconds = max(1.6, min(3.0, product.aisle_distance_m * 0.11))
        camera_id = self._bay_to_camera.get(product.bay_id, "CAM-PASILLO-01")
        try:
            await asyncio.sleep(walk_seconds)
            assignments = await self._repo.get_assignments(scenario_id, workspace_id)
            assign_entry = assignments.get(sku_id)
            if assign_entry is None or assign_entry[0] == "IDLE":
                return
            await self._repo.set_assignment_status(
                scenario_id, sku_id, "RESTOCKING", workspace_id
            )
            await self._recompute_and_broadcast(
                workspace_id, scenario_id, "INVENTORY_UPDATED", None
            )

            while True:
                await asyncio.sleep(0.55)
                assignments = await self._repo.get_assignments(scenario_id, workspace_id)
                current_assign = assignments.get(sku_id)
                if current_assign is None or current_assign[0] == "IDLE":
                    break
                inventory_map = await self._repo.get_inventory_map(scenario_id, workspace_id)
                current_state = inventory_map.get(sku_id)
                if (
                    current_state is None
                    or current_state.observed_shelf_stock >= product.shelf_capacity
                ):
                    await self._repo.set_assignment_status(
                        scenario_id, sku_id, "IDLE", workspace_id
                    )
                    await self._recompute_and_broadcast(
                        workspace_id, scenario_id, "INVENTORY_UPDATED", None
                    )
                    break

                missing = product.shelf_capacity - current_state.observed_shelf_stock
                step_qty = min(2, missing)
                event = StoreEventPayload(
                    event_id=f"cam-replenish-{uuid4()}",
                    scenario_id=scenario_id,
                    sku_id=sku_id,
                    event_type="SHELF_REPLENISH",
                    quantity=step_qty,
                    confidence=0.97,
                    camera_id=camera_id,
                    timestamp_ms=_now_ms(),
                )
                await self._repo.apply_event(event, workspace_id=workspace_id)
                await self._recompute_and_broadcast(
                    workspace_id,
                    scenario_id,
                    "INVENTORY_UPDATED",
                    event.event_id,
                )
        except asyncio.CancelledError:
            raise
        finally:
            if self.restock_workers.get(key) is asyncio.current_task():
                self.restock_workers.pop(key, None)

    async def _run_misplaced_recovery_worker(
        self,
        workspace_id: str,
        scenario_id: ScenarioId,
        drop_id: str,
        sku_id: str,
        quantity: int,
    ) -> None:
        key = (workspace_id, scenario_id, drop_id)
        try:
            await asyncio.sleep(6.5)
            dispatched = await self._repo.mark_misplaced_dispatched(
                scenario_id, drop_id, workspace_id
            )
            if dispatched is None:
                return
            await self._recompute_and_broadcast(
                workspace_id, scenario_id, "INVENTORY_UPDATED", None
            )
            await asyncio.sleep(5.5)
            event = StoreEventPayload(
                event_id=f"sim-recover-{drop_id}-{uuid4().hex[:8]}",
                scenario_id=scenario_id,
                sku_id=sku_id,
                event_type="MISPLACED_RECOVERED",
                quantity=quantity,
                confidence=1.0,
                drop_id=drop_id,
                timestamp_ms=_now_ms(),
            )
            try:
                await self._repo.apply_event(event, workspace_id=workspace_id)
                await self._recompute_and_broadcast(
                    workspace_id,
                    scenario_id,
                    "INVENTORY_UPDATED",
                    event.event_id,
                )
            except GoodStockDomainError as exc:
                logger.warning("Failed to recover misplaced drop %s: %s", drop_id, exc.message)
        finally:
            if self.misplaced_workers.get(key) is asyncio.current_task():
                self.misplaced_workers.pop(key, None)

    def _schedule_misplaced_recovery(
        self,
        workspace_id: str,
        scenario_id: ScenarioId,
        item: MisplacedItem,
    ) -> None:
        key = (workspace_id, scenario_id, item.drop_id)
        existing = self.misplaced_workers.get(key)
        if existing is not None and not existing.done():
            return
        self.misplaced_workers[key] = asyncio.create_task(
            self._run_misplaced_recovery_worker(
                workspace_id=workspace_id,
                scenario_id=scenario_id,
                drop_id=item.drop_id,
                sku_id=item.sku_id,
                quantity=item.quantity,
            )
        )

    async def run_reconciliation_sweeper(
        self,
        get_active_workspaces: Callable[[ScenarioId], set[str]],
    ) -> None:
        while True:
            await asyncio.sleep(30.0)
            sim_workspaces = get_active_workspaces("sim_lider") | {DEFAULT_WORKSPACE_ID}
            for workspace_id in sim_workspaces:
                generated = await self._repo.sweep_expired_removals(
                    "sim_lider", workspace_id=workspace_id
                )
                if generated:
                    await self._recompute_and_broadcast(
                        workspace_id, "sim_lider", "ALERT_UPDATED", None
                    )
            live_generated = await self._repo.sweep_expired_removals(
                "live_camera", workspace_id=SHARED_LIVE_CAMERA_WORKSPACE_ID
            )
            if live_generated:
                await self._recompute_and_broadcast(
                    SHARED_LIVE_CAMERA_WORKSPACE_ID, "live_camera", "ALERT_UPDATED", None
                )

    async def _step_workspace(
        self,
        workspace_id: str,
        broadcast_only: Callable[[str, ScenarioId, WsFrameType], Awaitable[None]],
    ) -> None:
        scenario_id: ScenarioId = "sim_lider"
        settings = await self._repo.get_settings(scenario_id, workspace_id)
        if not settings.shopper_sim_enabled:
            return

        rng = self._rngs.get(workspace_id)
        if rng is None:
            rng = random.Random(hash((2026, workspace_id)))
            self._rngs[workspace_id] = rng
        shopper_targets = self._shopper_targets.get(workspace_id)
        if shopper_targets is None:
            shopper_targets = {
                f"cart-sim-{slot + 1}": rng.randint(3, MAX_CART_UNITS)
                for slot in range(SIM_SHOPPER_COUNT)
            }
            self._shopper_targets[workspace_id] = shopper_targets

        key = (workspace_id, scenario_id)
        carts = self.active_carts.get(key)
        if not carts:
            self.reset_carts(scenario_id, workspace_id)
            carts = self.active_carts[key]

        misplaced_items = await self._repo.get_misplaced_items(scenario_id, workspace_id)
        for pending_drop in misplaced_items:
            if pending_drop.status == "MISPLACED":
                self._schedule_misplaced_recovery(workspace_id, scenario_id, pending_drop)

        cursor = self._slot_cursors.get(workspace_id, 0)
        slot = cursor % len(carts)
        self._slot_cursors[workspace_id] = cursor + 1
        cart = carts[slot]
        cart_id = cart.cart_id
        items_map: dict[str, int] = {line.sku_id: line.quantity for line in cart.items}
        total_units = sum(items_map.values())
        target_units = shopper_targets.get(cart_id, MAX_CART_UNITS)
        inventory_map = await self._repo.get_inventory_map(scenario_id, workspace_id)
        assignments = await self._repo.get_assignments(scenario_id, workspace_id)

        if cart.phase == "CHECKOUT" and total_units > 0:
            last_ack: str | None = None
            for sku_id, line_qty in list(items_map.items()):
                st = inventory_map.get(sku_id)
                if st is None:
                    continue
                sell_qty = min(line_qty, st.active_cart_qty, st.accounting_stock)
                if sell_qty <= 0:
                    continue
                pos_event = StoreEventPayload(
                    event_id=f"sim-pos-{cart_id}-{uuid4().hex[:10]}",
                    scenario_id=scenario_id,
                    sku_id=sku_id,
                    event_type="POS_SALE",
                    quantity=sell_qty,
                    confidence=1.0,
                    cart_id=cart_id,
                    timestamp_ms=_now_ms(),
                )
                try:
                    await self._repo.apply_event(pos_event, workspace_id=workspace_id)
                    last_ack = pos_event.event_id
                except GoodStockDomainError as exc:
                    logger.warning("Simulated POS_SALE skipped for %s: %s", sku_id, exc.message)
            carts[slot] = ActiveShopperCart(
                cart_id=cart_id,
                shopper_slot=slot,
                phase="BROWSING",
                max_capacity=MAX_CART_UNITS,
                total_units=0,
                items=[],
                target_sku_id=None,
                target_position=None,
            )
            shopper_targets[cart_id] = rng.randint(3, MAX_CART_UNITS)
            await self._recompute_and_broadcast(
                workspace_id, scenario_id, "INVENTORY_UPDATED", last_ack
            )
            return

        if total_units >= target_units or total_units >= MAX_CART_UNITS:
            carts[slot] = ActiveShopperCart(
                cart_id=cart_id,
                shopper_slot=slot,
                phase="CHECKOUT",
                max_capacity=MAX_CART_UNITS,
                total_units=total_units,
                items=[CartLineItem(sku_id=k, quantity=v) for k, v in items_map.items()],
                target_sku_id=None,
                target_position=CHECKOUT_TARGET,
            )
            await broadcast_only(workspace_id, scenario_id, "INVENTORY_UPDATED")
            return

        if total_units >= 2 and rng.random() < 0.18:
            drop_sku = rng.choice(list(items_map.keys()))
            occupied_zones = {
                item.found_zone_id
                for item in misplaced_items
                if item.status != "RECOVERED"
            }
            available_spots = [
                spot for spot in MISPLACED_DROP_SPOTS if spot[0] not in occupied_zones
            ]
            zone_id, zone_label, drop_pos = rng.choice(
                available_spots if available_spots else MISPLACED_DROP_SPOTS
            )
            drop_id = f"drop-{uuid4().hex[:10]}"
            misplaced_event = StoreEventPayload(
                event_id=f"sim-misplaced-{drop_id}",
                scenario_id=scenario_id,
                sku_id=drop_sku,
                event_type="ITEM_MISPLACED",
                quantity=1,
                confidence=0.94,
                cart_id=cart_id,
                drop_id=drop_id,
                found_zone_id=zone_id,
                found_label=zone_label,
                position=drop_pos,
                timestamp_ms=_now_ms(),
            )
            try:
                await self._repo.apply_event(misplaced_event, workspace_id=workspace_id)
                items_map[drop_sku] -= 1
                if items_map[drop_sku] <= 0:
                    items_map.pop(drop_sku, None)
                next_total = sum(items_map.values())
                carts[slot] = ActiveShopperCart(
                    cart_id=cart_id,
                    shopper_slot=slot,
                    phase="DROPPING_MISPLACED",
                    max_capacity=MAX_CART_UNITS,
                    total_units=next_total,
                    items=[CartLineItem(sku_id=k, quantity=v) for k, v in items_map.items()],
                    target_sku_id=drop_sku,
                    target_position=drop_pos,
                )
                updated_misplaced = await self._repo.get_misplaced_items(
                    scenario_id, workspace_id
                )
                for item in updated_misplaced:
                    if item.drop_id == drop_id:
                        self._schedule_misplaced_recovery(workspace_id, scenario_id, item)
                        break
                await self._recompute_and_broadcast(
                    workspace_id,
                    scenario_id,
                    "INVENTORY_UPDATED",
                    misplaced_event.event_id,
                )
            except GoodStockDomainError as exc:
                logger.warning("Simulated ITEM_MISPLACED skipped: %s", exc.message)
            return

        candidates: list[tuple[ProductSpec, SkuInventoryState]] = []
        products = await self._repo.list_products(workspace_id, scenario_id)
        for product in products:
            state = inventory_map.get(product.sku_id)
            if state is not None and state.observed_shelf_stock > 0:
                candidates.append((product, state))
        if not candidates:
            return
        weights = [
            max(0.5, prod.hourly_velocity) * (0.35 if prod.sku_id in assignments else 1.0)
            for prod, _ in candidates
        ]
        chosen_prod, chosen_state = rng.choices(candidates, weights=weights, k=1)[0]
        remaining_space = max(0, MAX_CART_UNITS - total_units)
        if remaining_space <= 0:
            return
        qty = min(
            chosen_state.observed_shelf_stock,
            remaining_space,
            2 if rng.random() < 0.25 else 1,
        )
        camera_id = self._bay_to_camera.get(chosen_prod.bay_id, "CAM-PASILLO-01")
        pick_event = StoreEventPayload(
            event_id=f"sim-shopper-{uuid4()}",
            scenario_id=scenario_id,
            sku_id=chosen_prod.sku_id,
            event_type="SHELF_REMOVAL",
            quantity=qty,
            confidence=0.95,
            camera_id=camera_id,
            cart_id=cart_id,
            timestamp_ms=_now_ms(),
        )
        try:
            await self._repo.apply_event(pick_event, workspace_id=workspace_id)
            items_map[chosen_prod.sku_id] = items_map.get(chosen_prod.sku_id, 0) + qty
            next_total = sum(items_map.values())
            carts[slot] = ActiveShopperCart(
                cart_id=cart_id,
                shopper_slot=slot,
                phase="PICKING",
                max_capacity=MAX_CART_UNITS,
                total_units=next_total,
                items=[CartLineItem(sku_id=k, quantity=v) for k, v in items_map.items()],
                target_sku_id=chosen_prod.sku_id,
                target_position=None,
            )
            await self._recompute_and_broadcast(
                workspace_id,
                scenario_id,
                "INVENTORY_UPDATED",
                pick_event.event_id,
            )
        except GoodStockDomainError as exc:
            logger.warning("Simulated SHELF_REMOVAL skipped: %s", exc.message)

    async def run_shopper_loop(
        self,
        broadcast_only: Callable[[str, ScenarioId, WsFrameType], Awaitable[None]],
        get_active_workspaces: Callable[[ScenarioId], set[str]],
    ) -> None:
        while True:
            await asyncio.sleep(2.2)
            if not self.enabled:
                continue
            active_workspaces = get_active_workspaces("sim_lider")
            for workspace_id in active_workspaces:
                await self._step_workspace(workspace_id, broadcast_only)


type EnvelopeBuilder = Callable[
    [str, ScenarioId, WsFrameType, str | None], Awaitable[WsEnvelope]
]
