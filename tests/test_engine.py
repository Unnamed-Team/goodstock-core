import time
from pathlib import Path

import httpx
import orjson
import pytest

from src.engine.causal_basket import CausalBasketEngine
from src.engine.dark_inventory import ParticleFilterEngine
from src.engine.rescue_agent import CheckoutRescueAgent
from src.engine.restock_optimizer import RestockOptimizer
from src.gen.contracts import (
    CatalogContract,
    ScenarioId,
    SkuInventoryState,
    StoreAnchorsContract,
)

CONTRACTS_DIR: Path = Path(__file__).resolve().parents[2] / "contracts"


def _load_catalog() -> CatalogContract:
    return CatalogContract.model_validate_json(
        (CONTRACTS_DIR / "catalog_lider_demo.json").read_bytes()
    )


def _load_anchors() -> StoreAnchorsContract:
    return StoreAnchorsContract.model_validate_json(
        (CONTRACTS_DIR / "store_anchors_demo.json").read_bytes()
    )


def _build_initial_states(
    catalog: CatalogContract,
    scenario_id: ScenarioId = "sim_lider",
    overrides: dict[str, dict[str, int]] | None = None,
) -> list[SkuInventoryState]:
    now_ms = int(time.time() * 1000)
    states: list[SkuInventoryState] = []
    for product in catalog.products:
        custom = overrides.get(product.sku_id, {}) if overrides else {}
        observed = custom.get("observed_shelf_stock", product.initial_stock)
        backroom = custom.get("backroom_stock", 0)
        pending = custom.get("pending_removals", 0)
        reservations = custom.get("active_reservations", 0)
        available = custom.get("available_online", max(0, observed - reservations))
        erp = custom.get("erp_stock", product.initial_stock)
        accounting = custom.get("accounting_stock", observed)
        states.append(
            SkuInventoryState(
                scenario_id=scenario_id,
                sku_id=product.sku_id,
                erp_stock=erp,
                accounting_stock=accounting,
                observed_shelf_stock=observed,
                pending_removals=pending,
                backroom_stock=backroom,
                active_reservations=reservations,
                available_online=available,
                estimated_cart_stock=0.0,
                stockout_probability=0.0,
                updated_at_ms=now_ms,
            )
        )
    return states


def test_particle_filter_bounds_and_depleted_shelf() -> None:
    catalog = _load_catalog()
    engine = ParticleFilterEngine(catalog=catalog, n_particles=256, seed=42)
    states = _build_initial_states(
        catalog,
        scenario_id="sim_lider",
        overrides={
            "SKU-PAN-COMPLETO": {
                "observed_shelf_stock": 0,
                "pending_removals": 8,
                "available_online": 0,
            },
            "SKU-VIENESA-5UN": {
                "observed_shelf_stock": 4,
                "pending_removals": 5,
                "available_online": 4,
            },
        },
    )

    estimates = engine.estimate_batch("sim_lider", states)
    assert len(estimates) == len(catalog.products)

    for est in estimates.values():
        assert est.estimated_cart_stock >= 0.0
        assert est.p10_cart_stock >= 0.0
        assert est.p10_cart_stock <= est.p90_cart_stock
        assert 0.0 <= est.stockout_probability <= 1.0

    depleted = estimates["SKU-PAN-COMPLETO"]
    assert depleted.stockout_probability == 1.0


def test_particle_filter_scenario_isolation() -> None:
    catalog = _load_catalog()
    engine = ParticleFilterEngine(catalog=catalog, n_particles=256, seed=99)
    reference_engine = ParticleFilterEngine(catalog=catalog, n_particles=256, seed=99)

    stressed_sim_states = _build_initial_states(
        catalog,
        scenario_id="sim_lider",
        overrides={
            "SKU-PAN-COMPLETO": {
                "observed_shelf_stock": 0,
                "pending_removals": 14,
                "available_online": 0,
            },
            "SKU-PALTA-HASS": {
                "observed_shelf_stock": 1,
                "pending_removals": 9,
                "available_online": 1,
            },
        },
    )
    for _ in range(3):
        engine.estimate_batch("sim_lider", stressed_sim_states)

    live_states = _build_initial_states(catalog, scenario_id="live_camera")
    live_estimates = engine.estimate_batch("live_camera", live_states)
    reference_live = reference_engine.estimate_batch("live_camera", live_states)

    for sku_id, expected in reference_live.items():
        actual = live_estimates[sku_id]
        assert actual.estimated_cart_stock == pytest.approx(expected.estimated_cart_stock)
        assert actual.p10_cart_stock == pytest.approx(expected.p10_cart_stock)
        assert actual.p90_cart_stock == pytest.approx(expected.p90_cart_stock)
        assert actual.stockout_probability == pytest.approx(expected.stockout_probability)

    engine.reset("sim_lider")
    live_after_sim_reset = engine.estimate_batch("live_camera", live_states)
    reference_live_next = reference_engine.estimate_batch("live_camera", live_states)
    for sku_id, expected in reference_live_next.items():
        assert live_after_sim_reset[sku_id].estimated_cart_stock == pytest.approx(
            expected.estimated_cart_stock
        )


def test_causal_basket_and_optimizer_prioritize_pan_completo() -> None:
    catalog = _load_catalog()
    anchors = _load_anchors()
    particle_filter = ParticleFilterEngine(catalog=catalog, n_particles=256, seed=42)
    causal_engine = CausalBasketEngine(catalog=catalog)
    optimizer = RestockOptimizer(catalog=catalog, anchors=anchors)

    non_causal_sku = "SKU-KETCHUP-JB"
    states = _build_initial_states(
        catalog,
        scenario_id="sim_lider",
        overrides={
            "SKU-PAN-COMPLETO": {
                "observed_shelf_stock": 0,
                "pending_removals": 6,
                "available_online": 0,
            },
            non_causal_sku: {
                "observed_shelf_stock": 0,
                "pending_removals": 6,
                "available_online": 0,
            },
        },
    )

    estimates = particle_filter.estimate_batch("sim_lider", states)
    estimated_carts = {
        sku_id: est.estimated_cart_stock for sku_id, est in estimates.items()
    }
    stockout_probs = {
        sku_id: est.stockout_probability for sku_id, est in estimates.items()
    }
    cbar_map = causal_engine.compute_cbar(stockout_probs)

    pan_cbar = cbar_map["SKU-PAN-COMPLETO"]
    non_causal_cbar = cbar_map[non_causal_sku]

    assert pan_cbar.cascade_loss_clp > pan_cbar.direct_loss_clp
    assert pan_cbar.cascade_loss_clp > non_causal_cbar.cascade_loss_clp
    assert non_causal_cbar.cascade_loss_clp == 0
    assert pan_cbar.total_cbar_clp > non_causal_cbar.total_cbar_clp

    tasks = optimizer.rank_tasks(
        scenario_id="sim_lider",
        states=states,
        estimated_carts=estimated_carts,
        stockout_probs=stockout_probs,
        cbar_map=cbar_map,
    )
    assert len(tasks) >= 2
    assert tasks[0].sku_id == "SKU-PAN-COMPLETO"
    assert tasks[0].priority_rank == 1
    assert tasks[0].cascade_loss_clp > tasks[0].direct_loss_clp


def test_full_engine_tick_benchmark_under_5ms() -> None:
    catalog = _load_catalog()
    anchors = _load_anchors()
    particle_filter = ParticleFilterEngine(catalog=catalog, n_particles=256, seed=42)
    causal_engine = CausalBasketEngine(catalog=catalog)
    optimizer = RestockOptimizer(catalog=catalog, anchors=anchors)

    states = _build_initial_states(
        catalog,
        scenario_id="sim_lider",
        overrides={
            "SKU-PAN-COMPLETO": {
                "observed_shelf_stock": 1,
                "pending_removals": 10,
                "available_online": 1,
            },
            "SKU-VIENESA-5UN": {
                "observed_shelf_stock": 6,
                "pending_removals": 4,
                "available_online": 6,
            },
        },
    )

    warmup_estimates = particle_filter.estimate_batch("sim_lider", states)
    warmup_carts = {
        sku_id: est.estimated_cart_stock for sku_id, est in warmup_estimates.items()
    }
    warmup_probs = {
        sku_id: est.stockout_probability for sku_id, est in warmup_estimates.items()
    }
    warmup_cbar = causal_engine.compute_cbar(warmup_probs)
    optimizer.rank_tasks(
        scenario_id="sim_lider",
        states=states,
        estimated_carts=warmup_carts,
        stockout_probs=warmup_probs,
        cbar_map=warmup_cbar,
    )

    started = time.perf_counter()
    estimates = particle_filter.estimate_batch("sim_lider", states)
    estimated_carts = {
        sku_id: est.estimated_cart_stock for sku_id, est in estimates.items()
    }
    stockout_probs = {
        sku_id: est.stockout_probability for sku_id, est in estimates.items()
    }
    cbar_map = causal_engine.compute_cbar(stockout_probs)
    tasks = optimizer.rank_tasks(
        scenario_id="sim_lider",
        states=states,
        estimated_carts=estimated_carts,
        stockout_probs=stockout_probs,
        cbar_map=cbar_map,
    )
    elapsed_ms = (time.perf_counter() - started) * 1000.0

    assert len(tasks) > 0
    assert elapsed_ms < 5.0


@pytest.mark.asyncio
async def test_rescue_agent_deterministic_ram_fallback() -> None:
    catalog = _load_catalog()
    states = _build_initial_states(
        catalog,
        scenario_id="sim_lider",
        overrides={
            "SKU-PAN-COMPLETO": {
                "observed_shelf_stock": 0,
                "available_online": 0,
            },
        },
    )
    inventory_by_sku = {state.sku_id: state for state in states}
    agent = CheckoutRescueAgent(
        catalog=catalog,
        gemini_api_key="",
        groq_api_key="",
    )

    offer = await agent.recommend(
        original_sku_id="SKU-PAN-COMPLETO",
        cart_sku_ids=["SKU-PAN-COMPLETO", "SKU-VIENESA-5UN", "SKU-PALTA-HASS"],
        inventory_by_sku=inventory_by_sku,
    )

    assert offer is not None
    assert offer.source == "deterministic_ram"
    assert offer.original_sku_id == "SKU-PAN-COMPLETO"
    assert inventory_by_sku[offer.substitute_sku_id].available_online > 0
    assert 5 <= offer.discount_pct <= 15
    assert offer.discounted_price_clp < offer.original_price_clp
    assert offer.latency_ms < 5.0
    reason_lower = offer.reason.lower()
    assert "completo" in reason_lower or "once" in reason_lower


@pytest.mark.asyncio
async def test_rescue_agent_mocked_gemini_flash_valid_and_clamped() -> None:
    catalog = _load_catalog()
    states = _build_initial_states(
        catalog,
        scenario_id="sim_lider",
        overrides={
            "SKU-PAN-COMPLETO": {
                "observed_shelf_stock": 0,
                "available_online": 0,
            },
        },
    )
    inventory_by_sku = {state.sku_id: state for state in states}

    def _handler(_request: httpx.Request) -> httpx.Response:
        decision_json = orjson.dumps(
            {
                "substitute_sku_id": "SKU-PAN-ARTESANO",
                "discount_pct": 45,
                "reason": "Pan artesano en stock para tus completos con vienesa y palta.",
            }
        ).decode("utf-8")
        body = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"text": decision_json},
                        ]
                    }
                }
            ]
        }
        return httpx.Response(status_code=200, content=orjson.dumps(body))

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        agent = CheckoutRescueAgent(
            catalog=catalog,
            gemini_api_key="fake-gemini-key",
            groq_api_key="",
            http_client=client,
        )
        offer = await agent.recommend(
            original_sku_id="SKU-PAN-COMPLETO",
            cart_sku_ids=["SKU-PAN-COMPLETO", "SKU-VIENESA-5UN", "SKU-PALTA-HASS"],
            inventory_by_sku=inventory_by_sku,
        )

    assert offer is not None
    assert offer.source == "gemini_flash"
    assert offer.substitute_sku_id == "SKU-PAN-ARTESANO"
    assert 5 <= offer.discount_pct <= 15
    assert offer.discounted_price_clp < offer.original_price_clp


@pytest.mark.asyncio
async def test_rescue_agent_network_timeout_falls_back_to_ram() -> None:
    catalog = _load_catalog()
    states = _build_initial_states(
        catalog,
        scenario_id="sim_lider",
        overrides={
            "SKU-PAN-COMPLETO": {
                "observed_shelf_stock": 0,
                "available_online": 0,
            },
        },
    )
    inventory_by_sku = {state.sku_id: state for state in states}

    def _timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("simulated connect timeout", request=request)

    transport = httpx.MockTransport(_timeout_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        agent = CheckoutRescueAgent(
            catalog=catalog,
            gemini_api_key="fake-gemini-key",
            groq_api_key="",
            http_client=client,
        )
        offer = await agent.recommend(
            original_sku_id="SKU-PAN-COMPLETO",
            cart_sku_ids=["SKU-PAN-COMPLETO", "SKU-VIENESA-5UN", "SKU-PALTA-HASS"],
            inventory_by_sku=inventory_by_sku,
        )

    assert offer is not None
    assert offer.source == "deterministic_ram"
    assert inventory_by_sku[offer.substitute_sku_id].available_online > 0
    assert 5 <= offer.discount_pct <= 15


@pytest.mark.asyncio
async def test_rescue_agent_hallucinated_out_of_stock_sku_falls_back() -> None:
    catalog = _load_catalog()
    states = _build_initial_states(
        catalog,
        scenario_id="sim_lider",
        overrides={
            "SKU-PAN-COMPLETO": {
                "observed_shelf_stock": 0,
                "available_online": 0,
            },
            "SKU-PAN-ARTESANO": {
                "observed_shelf_stock": 0,
                "available_online": 0,
            },
        },
    )
    inventory_by_sku = {state.sku_id: state for state in states}

    def _hallucinating_handler(_request: httpx.Request) -> httpx.Response:
        decision_json = orjson.dumps(
            {
                "substitute_sku_id": "SKU-PAN-ARTESANO",
                "discount_pct": 10,
                "reason": "Sustituto sugerido por modelo sin stock real.",
            }
        ).decode("utf-8")
        body = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"text": decision_json},
                        ]
                    }
                }
            ]
        }
        return httpx.Response(status_code=200, content=orjson.dumps(body))

    transport = httpx.MockTransport(_hallucinating_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        agent = CheckoutRescueAgent(
            catalog=catalog,
            gemini_api_key="fake-gemini-key",
            groq_api_key="",
            http_client=client,
        )
        offer = await agent.recommend(
            original_sku_id="SKU-PAN-COMPLETO",
            cart_sku_ids=["SKU-PAN-COMPLETO", "SKU-VIENESA-5UN", "SKU-PALTA-HASS"],
            inventory_by_sku=inventory_by_sku,
        )

    assert offer is not None
    assert offer.source == "deterministic_ram"
    assert offer.substitute_sku_id == "SKU-PAN-MOLDE"
    assert inventory_by_sku[offer.substitute_sku_id].available_online > 0


def test_backroom_covered_reservations_do_not_spike_shelf_stockout() -> None:
    catalog = _load_catalog()
    particle_filter = ParticleFilterEngine(catalog=catalog, n_particles=256, seed=42)
    states = _build_initial_states(
        catalog,
        scenario_id="sim_lider",
        overrides={
            "SKU-PAN-COMPLETO": {
                "observed_shelf_stock": 16,
                "backroom_stock": 64,
                "pending_removals": 0,
                "active_reservations": 24,
            }
        },
    )
    estimates = particle_filter.estimate_batch("sim_lider", states)
    assert estimates["SKU-PAN-COMPLETO"].stockout_probability < 0.25
