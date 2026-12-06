import asyncio

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.gen.contracts import StoreEventPayload
from src.storage.repository import InventoryRepository


async def test_20_concurrent_checkout_reservations_for_last_unit(
    repo: InventoryRepository,
) -> None:
    sku_id = "SKU-PAN-COMPLETO"
    initial = (await repo.get_inventory_map("sim_lider"))[sku_id]
    deplete_qty = initial.available_online - 1

    await repo.apply_event(
        StoreEventPayload(
            event_id="evt-deplete-to-one",
            scenario_id="sim_lider",
            sku_id=sku_id,
            event_type="ORDER_RESERVED",
            quantity=deplete_qty,
            confidence=1.0,
            timestamp_ms=1_000_000,
        ),
        now_ms=1_000_000,
    )
    pre_state = (await repo.get_inventory_map("sim_lider"))[sku_id]
    assert pre_state.available_online == 1

    results = await asyncio.gather(
        *(
            repo.reserve_checkout_item(
                scenario_id="sim_lider",
                idempotency_key=f"concurrent-order-{idx}",
                sku_id=sku_id,
                quantity=1,
                now_ms=1_001_000 + idx,
            )
            for idx in range(20)
        )
    )

    succeeded = [res for res in results if res[0] is True]
    rejected = [res for res in results if res[0] is False]
    assert len(succeeded) == 1
    assert len(rejected) == 19
    assert succeeded[0][3] is False

    final_state = (await repo.get_inventory_map("sim_lider"))[sku_id]
    assert final_state.available_online == 0
    assert final_state.active_reservations == deplete_qty + 1
    assert final_state.available_online >= 0
    assert final_state.accounting_stock >= 0
    assert final_state.observed_shelf_stock >= 0


async def test_duplicate_event_id_replay_sequential_and_concurrent(
    repo: InventoryRepository,
) -> None:
    sku_id = "SKU-LECHE-COLUN"
    initial = (await repo.get_inventory_map("sim_lider"))[sku_id]

    sequential_event = StoreEventPayload(
        event_id="evt-dup-seq-001",
        scenario_id="sim_lider",
        sku_id=sku_id,
        event_type="SHELF_REMOVAL",
        quantity=2,
        confidence=0.95,
        timestamp_ms=1_000_000,
    )
    first = await repo.apply_event(sequential_event, now_ms=1_000_000)
    second = await repo.apply_event(sequential_event, now_ms=1_000_500)

    assert first.deduplicated is False
    assert second.deduplicated is True
    assert second.seq == first.seq
    after_seq = (await repo.get_inventory_map("sim_lider"))[sku_id]
    assert after_seq.observed_shelf_stock == initial.observed_shelf_stock - 2
    assert after_seq.pending_removals == 2
    assert after_seq.available_online == initial.available_online - 2

    concurrent_event = StoreEventPayload(
        event_id="evt-dup-conc-002",
        scenario_id="sim_lider",
        sku_id=sku_id,
        event_type="SHELF_REMOVAL",
        quantity=3,
        confidence=0.95,
        timestamp_ms=1_002_000,
    )
    concurrent_results = await asyncio.gather(
        *(repo.apply_event(concurrent_event, now_ms=1_002_000) for _ in range(10))
    )
    fresh_count = sum(1 for item in concurrent_results if item.deduplicated is False)
    dedup_count = sum(1 for item in concurrent_results if item.deduplicated is True)
    assert fresh_count == 1
    assert dedup_count == 9

    after_conc = (await repo.get_inventory_map("sim_lider"))[sku_id]
    assert after_conc.observed_shelf_stock == initial.observed_shelf_stock - 5
    assert after_conc.pending_removals == 5
    assert after_conc.available_online == initial.available_online - 5


async def test_duplicate_idempotency_key_checkout_replay_repo(
    repo: InventoryRepository,
) -> None:
    sku_id = "SKU-BEBIDA-COLA"
    initial = (await repo.get_inventory_map("sim_lider"))[sku_id]
    idem_key = "idem-checkout-fixed-001"

    first_reserved, first_state, first_seq, first_dedup = await repo.reserve_checkout_item(
        scenario_id="sim_lider",
        idempotency_key=idem_key,
        sku_id=sku_id,
        quantity=3,
        now_ms=1_000_000,
    )
    replay_reserved, replay_state, replay_seq, replay_dedup = await repo.reserve_checkout_item(
        scenario_id="sim_lider",
        idempotency_key=idem_key,
        sku_id=sku_id,
        quantity=3,
        now_ms=1_000_100,
    )

    assert first_reserved is True
    assert first_dedup is False
    assert replay_reserved is True
    assert replay_dedup is True
    assert replay_seq == first_seq
    assert replay_state.available_online == first_state.available_online

    concurrent_replays = await asyncio.gather(
        *(
            repo.reserve_checkout_item(
                scenario_id="sim_lider",
                idempotency_key=idem_key,
                sku_id=sku_id,
                quantity=3,
                now_ms=1_000_200,
            )
            for _ in range(5)
        )
    )
    assert all(res[0] is True and res[3] is True for res in concurrent_replays)

    final_state = (await repo.get_inventory_map("sim_lider"))[sku_id]
    assert final_state.active_reservations == 3
    assert final_state.available_online == initial.available_online - 3


def test_duplicate_idempotency_key_checkout_replay_http(app: FastAPI) -> None:
    sku_id = "SKU-FIDEOS-CAROZZI"
    with TestClient(app) as client:
        before_rows = client.get("/api/inventory?scenario_id=sim_lider").json()
        inv_before = {item["sku_id"]: item for item in before_rows}
        initial_available = inv_before[sku_id]["available_online"]

        headers = {"Idempotency-Key": "http-idem-order-42"}
        body = {
            "scenario_id": "sim_lider",
            "items": [{"sku_id": sku_id, "quantity": 2}],
        }
        first_resp = client.post("/api/orders/checkout", json=body, headers=headers)
        second_resp = client.post("/api/orders/checkout", json=body, headers=headers)

        assert first_resp.status_code == 200
        assert second_resp.status_code == 200
        assert first_resp.json()["approved"] is True
        assert second_resp.json()["approved"] is True
        assert first_resp.json()["order_id"] == "http-idem-order-42"
        assert second_resp.json()["order_id"] == "http-idem-order-42"

        after_rows = client.get("/api/inventory?scenario_id=sim_lider").json()
        inv_after = {item["sku_id"]: item for item in after_rows}
        assert inv_after[sku_id]["active_reservations"] == 2
        assert inv_after[sku_id]["available_online"] == initial_available - 2
