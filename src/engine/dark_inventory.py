import math

import numpy as np
from numpy.typing import NDArray
from pydantic import BaseModel, ConfigDict, Field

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


def _normal_survival(z: NDArray[np.float64]) -> NDArray[np.float64]:
    scaled = z * (1.0 / math.sqrt(2.0))
    abs_x = np.minimum(np.abs(scaled), 25.0)
    t = 1.0 / (1.0 + 0.5 * abs_x)
    poly = (
        -1.26551223
        + t
        * (
            1.00002368
            + t
            * (
                0.37409196
                + t
                * (
                    0.09678418
                    + t
                    * (
                        -0.18628806
                        + t
                        * (
                            0.27886807
                            + t
                            * (
                                -1.13520398
                                + t
                                * (
                                    1.48851587
                                    + t * (-0.82215223 + t * 0.17087277)
                                )
                            )
                        )
                    )
                )
            )
        )
    )
    erfc_pos = t * np.exp(-np.square(abs_x) + poly)
    erfc_val = np.where(scaled >= 0.0, erfc_pos, 2.0 - erfc_pos)
    return np.asarray(np.clip(0.5 * erfc_val, 0.0, 1.0), dtype=np.float64)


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
        self._scenario_rngs: dict[ScenarioId, np.random.Generator] = {
            scenario: np.random.default_rng(seed) for scenario in SCENARIO_IDS
        }
        self._particles: dict[ScenarioId, NDArray[np.float64]] = {
            scenario: np.zeros((self._n_skus, self._n_particles), dtype=np.float64)
            for scenario in SCENARIO_IDS
        }
        self._log_weights: dict[ScenarioId, NDArray[np.float64]] = {
            scenario: np.full(
                (self._n_skus, self._n_particles),
                self._uniform_log_weight,
                dtype=np.float64,
            )
            for scenario in SCENARIO_IDS
        }
        self._prev_pending: dict[ScenarioId, NDArray[np.float64]] = {
            scenario: np.zeros(self._n_skus, dtype=np.float64)
            for scenario in SCENARIO_IDS
        }

    def reset(self, scenario_id: ScenarioId | None = None) -> None:
        targets: tuple[ScenarioId, ...] = (
            SCENARIO_IDS if scenario_id is None else (scenario_id,)
        )
        for target in targets:
            if target not in self._particles:
                raise ValueError(f"Unknown scenario_id: {target}")
            self._particles[target].fill(0.0)
            self._log_weights[target].fill(self._uniform_log_weight)
            self._prev_pending[target].fill(0.0)
            self._scenario_rngs[target] = np.random.default_rng(self._seed)
        if scenario_id is None:
            self._rng = np.random.default_rng(self._seed)

    def estimate_batch(
        self,
        scenario_id: ScenarioId,
        states: list[SkuInventoryState],
        horizon_minutes: float = 20.0,
    ) -> dict[str, DarkInventoryEstimate]:
        if scenario_id not in self._particles:
            raise ValueError(f"Unknown scenario_id: {scenario_id}")
        batch_size = len(states)
        if batch_size == 0:
            return {}

        rng = self._scenario_rngs[scenario_id]
        scenario_particles = self._particles[scenario_id]
        scenario_log_weights = self._log_weights[scenario_id]
        scenario_prev_pending = self._prev_pending[scenario_id]

        sku_indices = np.fromiter(
            (self._sku_to_idx[state.sku_id] for state in states),
            dtype=np.intp,
            count=batch_size,
        )
        pending = np.fromiter(
            (state.pending_removals for state in states),
            dtype=np.float64,
            count=batch_size,
        )
        observed_shelf = np.fromiter(
            (state.observed_shelf_stock for state in states),
            dtype=np.float64,
            count=batch_size,
        )
        active_reservations = np.fromiter(
            (state.active_reservations for state in states),
            dtype=np.float64,
            count=batch_size,
        )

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
        transit_noise = rng.normal(
            loc=0.0,
            scale=process_sigma,
            size=(batch_size, self._n_particles),
        )
        max_cart_bound = np.maximum(capacities_col * 2.0, pending_col * 2.0 + 16.0)
        propagated = np.clip(
            decayed_anchored + poisson_arrivals + transit_noise,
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

        max_log_w = np.max(unnorm_log_weights, axis=1, keepdims=True)
        shifted_log_w = np.maximum(unnorm_log_weights - max_log_w, -700.0)
        exp_shifted = np.exp(shifted_log_w)
        sum_exp = np.sum(exp_shifted, axis=1, keepdims=True)
        norm_log_weights = unnorm_log_weights - (max_log_w + np.log(sum_exp))
        weights = exp_shifted / sum_exp

        ess = 1.0 / np.sum(np.square(weights), axis=1)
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

        estimated_cart = np.maximum(0.0, np.sum(propagated * weights, axis=1))
        p10_cart, p90_cart = self._weighted_quantiles_10_90(propagated, weights)
        stockout_prob = self._compute_stockout_probability(
            propagated=propagated,
            weights=weights,
            velocities=velocities,
            capacities=capacities,
            pending=pending,
            observed_shelf=observed_shelf,
            active_reservations=active_reservations,
            horizon_minutes=horizon_minutes,
        )

        return {
            state.sku_id: DarkInventoryEstimate(
                sku_id=state.sku_id,
                estimated_cart_stock=float(estimated_cart[idx]),
                p10_cart_stock=float(p10_cart[idx]),
                p90_cart_stock=float(p90_cart[idx]),
                stockout_probability=float(stockout_prob[idx]),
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
        sort_idx = np.argsort(particles, axis=1)
        sorted_p = np.take_along_axis(particles, sort_idx, axis=1)
        sorted_w = np.take_along_axis(weights, sort_idx, axis=1)
        mid_cdf = np.cumsum(sorted_w, axis=1) - 0.5 * sorted_w

        row_offsets = np.arange(batch_size, dtype=np.float64)[:, None] * 2.0
        flat_cdf = (mid_cdf + row_offsets).ravel()
        row_base = np.arange(batch_size, dtype=np.intp) * self._n_particles
        max_idx = row_base + (self._n_particles - 1)
        flat_p = sorted_p.ravel()
        flat_mid = mid_cdf.ravel()

        p10 = self._interp_quantile_flat(
            quantile=0.10,
            row_offsets=row_offsets[:, 0],
            flat_cdf=flat_cdf,
            flat_mid=flat_mid,
            flat_p=flat_p,
            row_base=row_base,
            max_idx=max_idx,
        )
        p90 = self._interp_quantile_flat(
            quantile=0.90,
            row_offsets=row_offsets[:, 0],
            flat_cdf=flat_cdf,
            flat_mid=flat_mid,
            flat_p=flat_p,
            row_base=row_base,
            max_idx=max_idx,
        )
        return np.asarray(np.maximum(0.0, p10), dtype=np.float64), np.asarray(
            np.maximum(p10, p90), dtype=np.float64
        )

    def _interp_quantile_flat(
        self,
        quantile: float,
        row_offsets: NDArray[np.float64],
        flat_cdf: NDArray[np.float64],
        flat_mid: NDArray[np.float64],
        flat_p: NDArray[np.float64],
        row_base: NDArray[np.intp],
        max_idx: NDArray[np.intp],
    ) -> NDArray[np.float64]:
        raw_hi = np.searchsorted(flat_cdf, quantile + row_offsets, side="right")
        idx_hi = np.clip(raw_hi, row_base, max_idx)
        idx_lo = np.maximum(row_base, idx_hi - 1)
        c_lo = flat_mid[idx_lo]
        c_hi = flat_mid[idx_hi]
        span = c_hi - c_lo
        safe_span = np.where(span > 1e-12, span, 1.0)
        alpha = np.where(
            span > 1e-12,
            np.clip((quantile - c_lo) / safe_span, 0.0, 1.0),
            0.0,
        )
        val = flat_p[idx_lo] + alpha * (flat_p[idx_hi] - flat_p[idx_lo])
        return np.asarray(np.maximum(0.0, val), dtype=np.float64)

    def _compute_stockout_probability(
        self,
        propagated: NDArray[np.float64],
        weights: NDArray[np.float64],
        velocities: NDArray[np.float64],
        capacities: NDArray[np.float64],
        pending: NDArray[np.float64],
        observed_shelf: NDArray[np.float64],
        active_reservations: NDArray[np.float64],
        horizon_minutes: float,
    ) -> NDArray[np.float64]:
        effective_free_shelf = np.maximum(0.0, observed_shelf - active_reservations)
        if horizon_minutes <= 0.0:
            return np.asarray(
                np.where(effective_free_shelf <= 0.0, 1.0, 0.0),
                dtype=np.float64,
            )

        horizon_hours = horizon_minutes / 60.0
        lambda_h = velocities[:, None] * horizon_hours
        fill_ratio = np.clip(effective_free_shelf / capacities, 0.0, 1.0)[:, None]
        retention_pressure = (0.50 + 0.15 * (1.0 - fill_ratio)) * pending[
            :, None
        ] + 0.35 * propagated
        demand_mean = np.maximum(lambda_h + retention_pressure, 1e-6)

        dispersion = 0.20 + 0.10 * (1.0 - fill_ratio)
        demand_var = demand_mean + dispersion * np.square(demand_mean)
        gamma_shape = np.square(demand_mean) / demand_var

        free_col = effective_free_shelf[:, None]
        threshold = np.maximum(free_col - 0.5, 0.15)
        cube_ratio = np.cbrt(threshold / demand_mean)
        inv_nine_k = 1.0 / (9.0 * gamma_shape)
        z_score = (cube_ratio - (1.0 - inv_nine_k)) / np.sqrt(inv_nine_k)

        particle_stockout = _normal_survival(z_score)
        weighted_prob = np.sum(particle_stockout * weights, axis=1)
        result = np.where(
            effective_free_shelf <= 0.0,
            1.0,
            np.clip(weighted_prob, 0.0, 1.0),
        )
        return np.asarray(result, dtype=np.float64)
