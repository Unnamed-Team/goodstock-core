import math

import numpy as np
from numpy.typing import NDArray
from pydantic import BaseModel, ConfigDict, Field
from scipy.special import ndtr

from src.config import DEFAULT_WORKSPACE_ID
from src.gen.contracts import CatalogContract, ScenarioId, SkuInventoryState

__all__ = ["DarkInventoryEstimate", "ParticleFilterEngine"]

SCENARIO_IDS: tuple[ScenarioId, ...] = ("sim_lider", "live_camera")


class DarkInventoryEstimate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sku_id: str
    estimated_cart_stock: float = Field(ge=0.0)
    p10_cart_stock: float = Field(ge=0.0)
    p90_cart_stock: float = Field(ge=0.0)
    stockout_probability: float = Field(ge=0.0, le=1.0)


_ESTIMATE_FIELDS: set[str] = set(DarkInventoryEstimate.model_fields)


def _fast_estimate(
    sku_id: str,
    estimated_cart_stock: float,
    p10_cart_stock: float,
    p90_cart_stock: float,
    stockout_probability: float,
) -> DarkInventoryEstimate:
    obj = DarkInventoryEstimate.__new__(DarkInventoryEstimate)
    object.__setattr__(
        obj,
        "__dict__",
        {
            "sku_id": sku_id,
            "estimated_cart_stock": estimated_cart_stock,
            "p10_cart_stock": p10_cart_stock,
            "p90_cart_stock": p90_cart_stock,
            "stockout_probability": stockout_probability,
        },
    )
    object.__setattr__(obj, "__pydantic_fields_set__", _ESTIMATE_FIELDS)
    object.__setattr__(obj, "__pydantic_extra__", None)
    object.__setattr__(obj, "__pydantic_private__", None)
    return obj


def _normal_survival(z: NDArray[np.float64]) -> NDArray[np.float64]:
    return np.asarray(ndtr(-z), dtype=np.float64)


class ParticleFilterEngine:
    def __init__(
        self,
        catalog: CatalogContract,
        n_particles: int = 256,
        seed: int = 42,
    ) -> None:
        if n_particles < 1:
            raise ValueError("n_particles must be >= 1")
        self._n_skus: int = len(catalog.products)
        self._n_particles: int = n_particles
        self._seed: int = seed
        self._uniform_log_weight: float = -math.log(n_particles)
        self._uniform_weight: float = 1.0 / n_particles
        self._sku_to_idx: dict[str, int] = {
            product.sku_id: idx for idx, product in enumerate(catalog.products)
        }
        self._hourly_velocities: NDArray[np.float64] = np.array(
            [product.hourly_velocity for product in catalog.products],
            dtype=np.float64,
        )
        self._shelf_capacities: NDArray[np.float64] = np.array(
            [max(1, product.shelf_capacity) for product in catalog.products],
            dtype=np.float64,
        )
        self._particle_grid: NDArray[np.float64] = np.arange(
            n_particles, dtype=np.float64
        ).reshape(1, n_particles)
        self._rng: np.random.Generator = np.random.default_rng(seed)
        self._scenario_rngs: dict[tuple[str, ScenarioId], np.random.Generator] = {}
        self._particles: dict[tuple[str, ScenarioId], NDArray[np.float64]] = {}
        self._log_weights: dict[tuple[str, ScenarioId], NDArray[np.float64]] = {}
        self._prev_pending: dict[tuple[str, ScenarioId], NDArray[np.float64]] = {}

    def _ensure_bucket(
        self,
        workspace_id: str,
        scenario_id: ScenarioId,
    ) -> tuple[str, ScenarioId]:
        if scenario_id not in SCENARIO_IDS:
            raise ValueError(f"Unknown scenario_id: {scenario_id}")
        key = (workspace_id, scenario_id)
        if key not in self._particles:
            self._scenario_rngs[key] = np.random.default_rng(self._seed)
            self._particles[key] = np.zeros((self._n_skus, self._n_particles), dtype=np.float64)
            self._log_weights[key] = np.full(
                (self._n_skus, self._n_particles),
                self._uniform_log_weight,
                dtype=np.float64,
            )
            self._prev_pending[key] = np.zeros(self._n_skus, dtype=np.float64)
        return key

    def evict_workspace(self, workspace_id: str) -> None:
        for scenario_id in SCENARIO_IDS:
            key = (workspace_id, scenario_id)
            self._scenario_rngs.pop(key, None)
            self._particles.pop(key, None)
            self._log_weights.pop(key, None)
            self._prev_pending.pop(key, None)

    def copy_workspace_state_from(
        self,
        previous: "ParticleFilterEngine",
        workspace_id: str,
    ) -> None:
        if self._n_particles != previous._n_particles or self._n_skus == 0:
            return
        for scenario_id in SCENARIO_IDS:
            key = (workspace_id, scenario_id)
            if key not in previous._particles:
                continue
            self._ensure_bucket(workspace_id, scenario_id)
            prev_p = previous._particles[key]
            prev_w = previous._log_weights[key]
            prev_pend = previous._prev_pending[key]
            for sku_id, next_idx in self._sku_to_idx.items():
                prev_idx = previous._sku_to_idx.get(sku_id)
                if prev_idx is None:
                    continue
                self._particles[key][next_idx] = prev_p[prev_idx]
                self._log_weights[key][next_idx] = prev_w[prev_idx]
                self._prev_pending[key][next_idx] = prev_pend[prev_idx]

    def reset(
        self,
        scenario_id: ScenarioId | None = None,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> None:
        targets: tuple[ScenarioId, ...] = (
            SCENARIO_IDS if scenario_id is None else (scenario_id,)
        )
        for target in targets:
            key = self._ensure_bucket(workspace_id, target)
            self._particles[key].fill(0.0)
            self._log_weights[key].fill(self._uniform_log_weight)
            self._prev_pending[key].fill(0.0)
            self._scenario_rngs[key] = np.random.default_rng(self._seed)
        if scenario_id is None:
            self._rng = np.random.default_rng(self._seed)

    def estimate_batch(
        self,
        scenario_id: ScenarioId,
        states: list[SkuInventoryState],
        horizon_minutes: float = 20.0,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> dict[str, DarkInventoryEstimate]:
        key = self._ensure_bucket(workspace_id, scenario_id)
        batch_size = len(states)
        if batch_size == 0:
            return {}

        rng = self._scenario_rngs[key]
        scenario_particles = self._particles[key]
        scenario_log_weights = self._log_weights[key]
        scenario_prev_pending = self._prev_pending[key]

        sku_indices_list: list[int] = [0] * batch_size
        pending_list: list[float] = [0.0] * batch_size
        misplaced_list: list[float] = [0.0] * batch_size
        observed_list: list[float] = [0.0] * batch_size
        reserved_list: list[float] = [0.0] * batch_size
        backroom_list: list[float] = [0.0] * batch_size
        sku_to_idx = self._sku_to_idx
        for idx, state in enumerate(states):
            sku_indices_list[idx] = sku_to_idx[state.sku_id]
            pending_list[idx] = float(state.pending_removals)
            misplaced_list[idx] = float(state.misplaced_qty)
            observed_list[idx] = float(state.observed_shelf_stock)
            reserved_list[idx] = float(state.active_reservations)
            backroom_list[idx] = float(state.backroom_stock)
        sku_indices = np.array(sku_indices_list, dtype=np.intp)
        pending = np.array(pending_list, dtype=np.float64)
        misplaced = np.array(misplaced_list, dtype=np.float64)
        observed_shelf = np.array(observed_list, dtype=np.float64)
        active_reservations = np.array(reserved_list, dtype=np.float64)
        backroom_stock = np.array(backroom_list, dtype=np.float64)

        velocities = self._hourly_velocities[sku_indices]
        capacities = self._shelf_capacities[sku_indices]
        particles = scenario_particles[sku_indices]
        prev_log_weights = scenario_log_weights[sku_indices]
        prev_pending = scenario_prev_pending[sku_indices]

        pending_col = pending[:, None]
        velocities_col = velocities[:, None]
        capacities_col = capacities[:, None]

        delta_pending = pending - prev_pending
        inflow = np.maximum(0.0, delta_pending)[:, None]
        outflow = np.maximum(0.0, -delta_pending)[:, None]

        shifted = np.maximum(0.0, particles + inflow - outflow)
        decayed_anchored = 0.65 * (0.94 * shifted) + 0.35 * pending_col
        arrival_lam = np.maximum(
            0.01, velocities_col * (0.6 / 60.0) + 0.06 * pending_col
        )
        poisson_arrivals = rng.poisson(
            lam=arrival_lam,
            size=(batch_size, self._n_particles),
        ).astype(np.float64)
        process_sigma = 0.22 + 0.16 * np.sqrt(pending_col + 0.25)
        transit_noise = process_sigma * rng.standard_normal(
            (batch_size, self._n_particles)
        )
        max_cart_bound = np.maximum(capacities_col * 2.0, pending_col * 2.0 + 16.0)
        propagated = (decayed_anchored + poisson_arrivals + transit_noise).clip(
            0.0,
            max_cart_bound,
        )

        obs_scale = 0.65 + 0.35 * np.sqrt(pending_col) + 0.02 * velocities_col
        residual = propagated - pending_col
        scaled_residual = residual / obs_scale
        log_likelihood = -0.5 * np.square(scaled_residual) - 0.25 * np.abs(
            scaled_residual
        )
        unnorm_log_weights = prev_log_weights + log_likelihood

        max_log_w = unnorm_log_weights.max(axis=1, keepdims=True)
        shifted_log_w = unnorm_log_weights - max_log_w
        exp_shifted = np.exp(shifted_log_w)
        sum_exp = exp_shifted.sum(axis=1, keepdims=True)
        norm_log_weights = shifted_log_w - np.log(sum_exp)
        weights = exp_shifted / sum_exp

        ess = 1.0 / np.square(weights).sum(axis=1)
        resample_mask = ess < (0.5 * self._n_particles)
        if np.any(resample_mask):
            resample_count = int(np.count_nonzero(resample_mask))
            sub_weights = weights[resample_mask]
            sub_particles = propagated[resample_mask]
            cdf_res = np.cumsum(sub_weights, axis=1)
            cdf_res[:, -1] = 1.0
            u0 = rng.random((resample_count, 1))
            positions = (u0 + self._particle_grid) * self._uniform_weight
            row_offsets = np.arange(resample_count, dtype=np.float64)[:, None] * 2.0
            flat_cdf = (cdf_res + row_offsets).ravel()
            flat_pos = (positions + row_offsets).ravel()
            flat_idx = np.searchsorted(flat_cdf, flat_pos, side="right")
            row_base = (
                np.arange(resample_count, dtype=np.intp)[:, None] * self._n_particles
            )
            clamped_idx = np.clip(
                flat_idx.reshape(resample_count, self._n_particles),
                row_base,
                row_base + (self._n_particles - 1),
            )
            propagated[resample_mask] = sub_particles.ravel()[clamped_idx]
            weights[resample_mask] = self._uniform_weight
            norm_log_weights[resample_mask] = self._uniform_log_weight

        scenario_particles[sku_indices] = propagated
        scenario_log_weights[sku_indices] = norm_log_weights
        scenario_prev_pending[sku_indices] = pending

        estimated_cart = np.maximum(0.0, (propagated * weights).sum(axis=1))
        p10_cart, p90_cart = self._weighted_quantiles_10_90(propagated, weights)
        stockout_prob = self._compute_stockout_probability(
            propagated=propagated,
            weights=weights,
            velocities=velocities,
            capacities=capacities,
            pending=pending,
            misplaced=misplaced,
            observed_shelf=observed_shelf,
            active_reservations=active_reservations,
            backroom_stock=backroom_stock,
            horizon_minutes=horizon_minutes,
        )

        est_list: list[float] = estimated_cart.tolist()
        p10_list: list[float] = p10_cart.tolist()
        p90_list: list[float] = p90_cart.tolist()
        prob_list: list[float] = stockout_prob.tolist()
        return {
            state.sku_id: _fast_estimate(
                sku_id=state.sku_id,
                estimated_cart_stock=est_list[idx],
                p10_cart_stock=p10_list[idx],
                p90_cart_stock=p90_list[idx],
                stockout_probability=prob_list[idx],
            )
            for idx, state in enumerate(states)
        }

    def _weighted_quantiles_10_90(
        self,
        particles: NDArray[np.float64],
        weights: NDArray[np.float64],
    ) -> tuple[NDArray[np.float64], NDArray[np.float64]]:
        if self._n_particles == 1:
            single = np.maximum(0.0, particles[:, 0])
            return np.asarray(single, dtype=np.float64), np.asarray(
                single.copy(), dtype=np.float64
            )

        batch_size = particles.shape[0]
        sort_idx = particles.argsort(axis=1)
        row_arange = np.arange(batch_size, dtype=np.intp)[:, None]
        sorted_p = particles[row_arange, sort_idx]
        sorted_w = weights[row_arange, sort_idx]
        mid_cdf = sorted_w.cumsum(axis=1) - 0.5 * sorted_w

        base_offsets = np.arange(batch_size, dtype=np.float64) * 2.0
        flat_cdf = (mid_cdf + base_offsets[:, None]).ravel()
        row_base = np.arange(batch_size, dtype=np.intp) * self._n_particles
        max_idx = row_base + (self._n_particles - 1)
        flat_p = sorted_p.ravel()
        flat_mid = mid_cdf.ravel()

        targets = np.concatenate((0.10 + base_offsets, 0.90 + base_offsets))
        q_scalars = np.concatenate(
            (
                np.full(batch_size, 0.10, dtype=np.float64),
                np.full(batch_size, 0.90, dtype=np.float64),
            )
        )
        double_row_base = np.concatenate((row_base, row_base))
        double_max_idx = np.concatenate((max_idx, max_idx))
        raw_hi = np.searchsorted(flat_cdf, targets, side="right")
        idx_hi = raw_hi.clip(double_row_base, double_max_idx)
        idx_lo = np.maximum(double_row_base, idx_hi - 1)
        c_lo = flat_mid[idx_lo]
        c_hi = flat_mid[idx_hi]
        span = c_hi - c_lo
        valid = span > 1e-12
        safe_span = np.where(valid, span, 1.0)
        alpha = np.where(
            valid,
            ((q_scalars - c_lo) / safe_span).clip(0.0, 1.0),
            0.0,
        )
        vals = np.maximum(0.0, flat_p[idx_lo] + alpha * (flat_p[idx_hi] - flat_p[idx_lo]))
        p10 = vals[:batch_size]
        p90 = np.maximum(p10, vals[batch_size:])
        return np.asarray(p10, dtype=np.float64), np.asarray(p90, dtype=np.float64)

    def _compute_stockout_probability(
        self,
        propagated: NDArray[np.float64],
        weights: NDArray[np.float64],
        velocities: NDArray[np.float64],
        capacities: NDArray[np.float64],
        pending: NDArray[np.float64],
        misplaced: NDArray[np.float64],
        observed_shelf: NDArray[np.float64],
        active_reservations: NDArray[np.float64],
        backroom_stock: NDArray[np.float64],
        horizon_minutes: float,
    ) -> NDArray[np.float64]:
        shelf_reservations = np.maximum(0.0, active_reservations - backroom_stock)
        effective_free_shelf = np.maximum(0.0, observed_shelf - shelf_reservations)
        if horizon_minutes <= 0.0:
            return np.asarray(
                np.where(effective_free_shelf <= 0.0, 1.0, 0.0),
                dtype=np.float64,
            )

        horizon_hours = horizon_minutes / 60.0
        lambda_h = velocities[:, None] * horizon_hours
        fill_ratio = (effective_free_shelf / capacities).clip(0.0, 1.0)[:, None]
        active_cart = np.maximum(0.0, pending - misplaced)
        retention_pressure = (
            (0.50 + 0.15 * (1.0 - fill_ratio)) * active_cart[:, None]
            + (0.85 + 0.10 * (1.0 - fill_ratio)) * misplaced[:, None]
            + 0.35 * propagated
        )
        demand_mean = np.maximum(lambda_h + retention_pressure, 1e-6)

        dispersion = 0.20 + 0.10 * (1.0 - fill_ratio)
        inv_nine_k = (1.0 / demand_mean + dispersion) / 9.0

        free_col = effective_free_shelf[:, None]
        threshold = np.maximum(free_col - 0.5, 0.15)
        cube_ratio = np.cbrt(threshold / demand_mean)
        z_score = (cube_ratio - (1.0 - inv_nine_k)) / np.sqrt(inv_nine_k)

        particle_stockout = _normal_survival(z_score)
        weighted_prob = (particle_stockout * weights).sum(axis=1)
        result = np.where(
            effective_free_shelf <= 0.0,
            1.0,
            weighted_prob.clip(0.0, 1.0),
        )
        return np.asarray(result, dtype=np.float64)
