import numpy as np
from numpy.typing import NDArray
from pydantic import BaseModel, ConfigDict

from src.gen.contracts import CatalogContract


class CbarBreakdown(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sku_id: str
    direct_loss_clp: int
    cascade_loss_clp: int
    total_cbar_clp: int
    affected_companion_skus: list[str]


class CausalBasketEngine:
    def __init__(self, catalog: CatalogContract) -> None:
        self.sku_ids: list[str] = [product.sku_id for product in catalog.products]
        self._sku_index: dict[str, int] = {
            sku_id: idx for idx, sku_id in enumerate(self.sku_ids)
        }
        count = len(self.sku_ids)
        self.C: NDArray[np.float64] = np.zeros((count, count), dtype=np.float64)
        self.m: NDArray[np.float64] = np.array(
            [float(product.unit_margin_clp) for product in catalog.products],
            dtype=np.float64,
        )
        self.lambdas: NDArray[np.float64] = np.array(
            [float(product.hourly_velocity) for product in catalog.products],
            dtype=np.float64,
        )
        for link in catalog.causal_links:
            trigger_idx = self._sku_index.get(link.trigger_sku_id)
            dependent_idx = self._sku_index.get(link.dependent_sku_id)
            if (
                trigger_idx is not None
                and dependent_idx is not None
                and trigger_idx != dependent_idx
            ):
                clipped_prob = min(1.0, max(0.0, float(link.drop_probability)))
                if clipped_prob > float(self.C[trigger_idx, dependent_idx]):
                    self.C[trigger_idx, dependent_idx] = clipped_prob

        self.companion_skus: list[list[str]] = []
        for row_idx in range(count):
            row = self.C[row_idx]
            positive_indices = [
                col_idx for col_idx in range(count) if float(row[col_idx]) > 0.0
            ]
            positive_indices.sort(key=lambda col_idx: (-float(row[col_idx]), col_idx))
            self.companion_skus.append([self.sku_ids[col_idx] for col_idx in positive_indices])

    def compute_cbar(self, stockout_probs: dict[str, float]) -> dict[str, CbarBreakdown]:
        if not self.sku_ids:
            return {}

        raw_probs = np.array(
            [float(stockout_probs.get(sku_id, 0.0)) for sku_id in self.sku_ids],
            dtype=np.float64,
        )
        probs = np.clip(
            np.nan_to_num(raw_probs, nan=0.0, posinf=1.0, neginf=0.0),
            0.0,
            1.0,
        )
        direct_loss = probs * self.lambdas * self.m
        cascade_loss = probs * self.lambdas * (self.C @ self.m)
        total_cbar = direct_loss + cascade_loss

        direct_clp = np.maximum(0, np.rint(direct_loss).astype(np.int64))
        cascade_clp = np.maximum(0, np.rint(cascade_loss).astype(np.int64))
        total_clp = np.maximum(0, np.rint(total_cbar).astype(np.int64))

        return {
            sku_id: CbarBreakdown(
                sku_id=sku_id,
                direct_loss_clp=int(direct_clp[idx]),
                cascade_loss_clp=int(cascade_clp[idx]),
                total_cbar_clp=int(total_clp[idx]),
                affected_companion_skus=list(self.companion_skus[idx]),
            )
            for idx, sku_id in enumerate(self.sku_ids)
        }
