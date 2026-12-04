import numpy as np
from numpy.typing import NDArray

from src.engine.causal_basket import CbarBreakdown
from src.gen.contracts import (
    AssignmentStatus,
    CatalogContract,
    ProductSpec,
    RestockTask,
    ScenarioId,
    SkuInventoryState,
    StoreAnchorsContract,
    UrgencyLevel,
)

_RESTOCK_TASK_FIELDS: set[str] = set(RestockTask.model_fields)


class RestockOptimizer:
    def __init__(
        self,
        catalog: CatalogContract,
        anchors: StoreAnchorsContract,
        reg_epsilon: float = 0.12,
    ) -> None:
        self._reg_epsilon: float = max(1e-4, float(reg_epsilon))
        self._backroom_label: str = anchors.backroom_origin.label
        self._bay_to_camera: dict[str, str] = {
            bay.bay_id: bay.camera_id for bay in anchors.bays
        }
        self._default_camera_id: str = (
            anchors.cameras[0].camera_id if anchors.cameras else "CAM-PASILLO-01"
        )
        self._products: dict[str, ProductSpec] = {
            product.sku_id: product for product in catalog.products
        }
        self._sku_index: dict[str, int] = {
            product.sku_id: idx for idx, product in enumerate(catalog.products)
        }
        unique_bays = sorted({product.bay_id for product in catalog.products})
        self._bay_index: dict[str, int] = {
            bay_id: idx for idx, bay_id in enumerate(unique_bays)
        }

        count = len(catalog.products)
        if count > 0:
            raw_distances = np.array(
                [float(product.aisle_distance_m) for product in catalog.products],
                dtype=np.float64,
            )
            raw_seconds = np.array(
                [float(product.restock_seconds) for product in catalog.products],
                dtype=np.float64,
            )
            max_distance = max(1.0, float(np.max(raw_distances)))
            max_seconds = max(1.0, float(np.max(raw_seconds)))
            self._distances: NDArray[np.float64] = raw_distances
            self._restock_seconds: NDArray[np.float64] = raw_seconds
            self._norm_distances: NDArray[np.float64] = raw_distances / max_distance
            self._norm_seconds: NDArray[np.float64] = raw_seconds / max_seconds
            self._travel_costs: NDArray[np.float64] = (
                0.5 * self._norm_distances + 0.5 * self._norm_seconds
            )
            self._margins: NDArray[np.float64] = np.array(
                [float(product.unit_margin_clp) for product in catalog.products],
                dtype=np.float64,
            )
            self._capacities: NDArray[np.float64] = np.array(
                [float(max(1, product.shelf_capacity)) for product in catalog.products],
                dtype=np.float64,
            )
            self._bay_indices: NDArray[np.int64] = np.array(
                [self._bay_index[product.bay_id] for product in catalog.products],
                dtype=np.int64,
            )
        else:
            empty = np.zeros(0, dtype=np.float64)
            self._distances = empty
            self._restock_seconds = empty
            self._norm_distances = empty
            self._norm_seconds = empty
            self._travel_costs = empty
            self._margins = empty
            self._capacities = empty
            self._bay_indices = np.zeros(0, dtype=np.int64)

    def _classify_urgency(
        self,
        stockout_prob: float,
        observed_shelf_stock: int,
        total_cbar_clp: int,
        shelf_capacity: int | None = None,
    ) -> UrgencyLevel:
        if shelf_capacity is not None and observed_shelf_stock >= shelf_capacity:
            return "LOW"
        if stockout_prob >= 0.75 or observed_shelf_stock <= 2:
            return "CRITICAL"
        if stockout_prob >= 0.45 or total_cbar_clp >= 25000:
            return "HIGH"
        if stockout_prob >= 0.25:
            return "MEDIUM"
        return "LOW"

    def _solve_sinkhorn(
        self,
        cost_matrix: NDArray[np.float64],
        supply_weights: NDArray[np.float64],
        demand_weights: NDArray[np.float64],
        max_iters: int = 24,
    ) -> NDArray[np.float64]:
        kernel = np.exp(-cost_matrix / self._reg_epsilon)
        kernel_t = kernel.T
        u = np.ones_like(supply_weights)
        v = np.ones_like(demand_weights)

        for step in range(max_iters):
            check_conv = step >= 4 and (step & 3) == 3
            if check_conv:
                u_prev = u
            u = supply_weights / ((kernel @ v) + 1e-300)
            v = demand_weights / ((kernel_t @ u) + 1e-300)
            if check_conv and float(np.abs(u - u_prev).max()) < 1e-6:
                break

        row0_plan: NDArray[np.float64] = u[0] * kernel[0] * v
        trastienda_mass = max(1e-12, float(row0_plan.sum()))
        shares: NDArray[np.float64] = row0_plan / trastienda_mass
        return shares

    def _bellman_lookahead_scores(
        self,
        cbar_values: NDArray[np.float64],
        probs_values: NDArray[np.float64],
        margins_values: NDArray[np.float64],
        distances: NDArray[np.float64],
        restock_seconds: NDArray[np.float64],
        bay_indices: NDArray[np.int64],
        sinkhorn_shares: NDArray[np.float64],
    ) -> NDArray[np.float64]:
        service_effort = np.maximum(1.0, restock_seconds + distances * 0.8)
        effective_cbar = cbar_values + probs_values * margins_values * 0.05
        immediate_values: NDArray[np.float64] = (
            effective_cbar / service_effort
        ) * (1.0 + sinkhorn_shares)
        if immediate_values.shape[0] <= 1:
            return immediate_values

        same_bay = bay_indices[:, np.newaxis] == bay_indices[np.newaxis, :]
        distance_gap = np.abs(distances[:, np.newaxis] - distances[np.newaxis, :])
        step_distance = np.where(same_bay, 2.0, distance_gap + 8.0)
        transition_discount: NDArray[np.float64] = 0.06 * np.exp(-step_distance / 25.0)
        np.fill_diagonal(transition_discount, 0.0)

        bellman_values: NDArray[np.float64] = immediate_values.copy()
        for _ in range(2):
            continuation = (transition_discount * bellman_values[np.newaxis, :]).max(axis=1)
            bellman_values = immediate_values + continuation
        return bellman_values

    def rank_tasks(
        self,
        scenario_id: ScenarioId,
        states: list[SkuInventoryState],
        estimated_carts: dict[str, float],
        stockout_probs: dict[str, float],
        cbar_map: dict[str, CbarBreakdown],
        restocker_capacity_units: int = 48,
        assignments: dict[str, tuple[AssignmentStatus, int | None]] | None = None,
    ) -> list[RestockTask]:
        candidates: list[
            tuple[ProductSpec, SkuInventoryState, CbarBreakdown, int, float, float, int]
        ] = []
        seen_skus: set[str] = set()
        assignment_map = assignments or {}

        for state in states:
            sku_id = state.sku_id
            if sku_id in seen_skus:
                continue
            product = self._products.get(sku_id)
            catalog_idx = self._sku_index.get(sku_id)
            if product is None or catalog_idx is None:
                continue

            units_needed = max(0, product.shelf_capacity - state.observed_shelf_stock)

            raw_prob = float(stockout_probs.get(sku_id, state.stockout_probability))
            stockout_prob = min(1.0, max(0.0, raw_prob))
            cbar = cbar_map.get(sku_id)
            if cbar is None:
                cbar = CbarBreakdown(
                    sku_id=sku_id,
                    direct_loss_clp=0,
                    cascade_loss_clp=0,
                    total_cbar_clp=0,
                    affected_companion_skus=[],
                )

            raw_cart = float(estimated_carts.get(sku_id, state.estimated_cart_stock))
            estimated_cart = max(0.0, raw_cart)
            seen_skus.add(sku_id)
            candidates.append(
                (
                    product,
                    state,
                    cbar,
                    units_needed,
                    estimated_cart,
                    stockout_prob,
                    catalog_idx,
                )
            )

        count = len(candidates)
        if count == 0:
            return []

        cat_indices = np.array([item[6] for item in candidates], dtype=np.int64)
        units_arr = np.array([float(item[3]) for item in candidates], dtype=np.float64)
        carts_arr = np.array([item[4] for item in candidates], dtype=np.float64)
        probs_arr = np.array([item[5] for item in candidates], dtype=np.float64)
        cbar_arr = np.array(
            [float(item[2].total_cbar_clp) for item in candidates],
            dtype=np.float64,
        )
        margins_arr = self._margins[cat_indices]
        bay_arr = self._bay_indices[cat_indices]
        capacities_arr = self._capacities[cat_indices]

        distances = self._distances[cat_indices]
        restock_seconds = self._restock_seconds[cat_indices]
        travel_costs = self._travel_costs[cat_indices]

        effective_demands = np.maximum(1e-3, units_arr + 0.25 * carts_arr)
        total_demand = max(1.0, float(effective_demands.sum()))
        demand_weights: NDArray[np.float64] = effective_demands / total_demand

        capacity = float(max(1, restocker_capacity_units))
        pool_total = capacity + total_demand
        supply_weights = np.array(
            [capacity / pool_total, total_demand / pool_total],
            dtype=np.float64,
        )

        cbar_density = cbar_arr / np.maximum(1.0, units_arr)
        max_cbar_density = max(1.0, float(cbar_density.max()))
        norm_cbar_density = cbar_density / max_cbar_density

        trastienda_costs = 1.0 - norm_cbar_density + 0.35 * travel_costs
        slack_costs = 0.5 + 0.5 * norm_cbar_density
        cost_matrix = np.vstack((trastienda_costs, slack_costs))

        sinkhorn_shares = self._solve_sinkhorn(
            cost_matrix=cost_matrix,
            supply_weights=supply_weights,
            demand_weights=demand_weights,
        )
        bellman_scores = self._bellman_lookahead_scores(
            cbar_values=cbar_arr,
            probs_values=probs_arr,
            margins_values=margins_arr,
            distances=distances,
            restock_seconds=restock_seconds,
            bay_indices=bay_arr,
            sinkhorn_shares=sinkhorn_shares,
        )

        scarcity_ratios = (units_arr / capacities_arr).clip(0.0, 1.0)
        dynamic_scores = bellman_scores * (0.35 + 1.65 * scarcity_ratios) + probs_arr * 500.0
        bellman_list: list[float] = bellman_scores.tolist()
        dynamic_list: list[float] = dynamic_scores.tolist()
        sinkhorn_list: list[float] = sinkhorn_shares.tolist()
        sorted_indices = sorted(
            range(count),
            key=lambda idx: (
                1 if candidates[idx][3] <= 0 else 0,
                -(bellman_list[idx] if candidates[idx][3] <= 0 else dynamic_list[idx]),
                -candidates[idx][5],
                -candidates[idx][2].total_cbar_clp,
                candidates[idx][0].sku_id,
            ),
        )

        cap_limit = max(1, restocker_capacity_units)
        ranked_tasks: list[RestockTask] = []
        fields_set = _RESTOCK_TASK_FIELDS
        bay_to_cam = self._bay_to_camera
        default_cam = self._default_camera_id
        for rank_offset, idx in enumerate(sorted_indices):
            product, state, cbar, units_needed, estimated_cart, stockout_prob, _ = candidates[idx]
            urgency = self._classify_urgency(
                stockout_prob=stockout_prob,
                observed_shelf_stock=state.observed_shelf_stock,
                total_cbar_clp=cbar.total_cbar_clp,
                shelf_capacity=product.shelf_capacity,
            )
            camera_id = bay_to_cam.get(product.bay_id, default_cam)
            assign_entry = assignment_map.get(product.sku_id)
            assign_status: AssignmentStatus = (
                assign_entry[0] if assign_entry is not None else "IDLE"
            )
            dispatched_ms = assign_entry[1] if assign_entry is not None else None
            store_total = (
                state.observed_shelf_stock + state.pending_removals + state.backroom_stock
            )
            task = RestockTask.__new__(RestockTask)
            object.__setattr__(
                task,
                "__dict__",
                {
                    "task_id": f"task-{scenario_id}-{product.sku_id.lower()}",
                    "scenario_id": scenario_id,
                    "sku_id": product.sku_id,
                    "product_name": product.name,
                    "bay_id": product.bay_id,
                    "aisle": product.aisle,
                    "camera_id": camera_id,
                    "priority_rank": rank_offset + 1,
                    "urgency": urgency,
                    "units_to_restock": min(units_needed, cap_limit),
                    "observed_shelf_stock": state.observed_shelf_stock,
                    "shelf_capacity": product.shelf_capacity,
                    "backroom_stock": state.backroom_stock,
                    "pending_removals": state.pending_removals,
                    "active_cart_qty": state.active_cart_qty,
                    "misplaced_qty": state.misplaced_qty,
                    "store_total_stock": store_total,
                    "assignment_status": assign_status,
                    "dispatched_at_ms": dispatched_ms,
                    "estimated_cart_stock": round(estimated_cart, 4),
                    "stockout_probability": round(stockout_prob, 4),
                    "direct_loss_clp": cbar.direct_loss_clp,
                    "cascade_loss_clp": cbar.cascade_loss_clp,
                    "total_cbar_clp": cbar.total_cbar_clp,
                    "affected_companion_skus": list(cbar.affected_companion_skus),
                    "aisle_distance_m": product.aisle_distance_m,
                    "transport_weight": round(sinkhorn_list[idx], 6),
                },
            )
            object.__setattr__(task, "__pydantic_fields_set__", fields_set)
            object.__setattr__(task, "__pydantic_extra__", None)
            object.__setattr__(task, "__pydantic_private__", None)
            ranked_tasks.append(task)
        return ranked_tasks
