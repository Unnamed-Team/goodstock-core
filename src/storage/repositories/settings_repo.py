from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.domain.schemas import (
    OperatorSession,
    StoreSettings,
    UpdateSessionRequest,
    UpdateStoreSettingsRequest,
)
from src.gen.contracts import CatalogContract, ScenarioId
from src.storage.models import OperatorSessionRow, StoreSettingsRow


class SettingsRepository:
    def __init__(self, catalog: CatalogContract) -> None:
        self._catalog: CatalogContract = catalog

    def default_settings(self, scenario_id: ScenarioId) -> StoreSettings:
        return StoreSettings(
            scenario_id=scenario_id,
            reconciliation_window_seconds=self._catalog.reconciliation_window_seconds,
            low_confidence_threshold=self._catalog.low_confidence_threshold,
            shopper_sim_enabled=False,
            updated_at_ms=0,
        )

    def default_session(self) -> OperatorSession:
        return OperatorSession(
            session_id="default",
            operator_name="Operador Turno",
            role="SUPERVISOR",
            store_name=self._catalog.store_name,
            active=True,
            updated_at_ms=0,
        )

    async def seed_session(self, session: AsyncSession, now_ms: int) -> None:
        await session.execute(
            sqlite_insert(OperatorSessionRow)
            .values(
                session_id="default",
                operator_name="Operador Turno",
                role="SUPERVISOR",
                store_name=self._catalog.store_name,
                active=True,
                updated_at_ms=now_ms,
            )
            .on_conflict_do_nothing(index_elements=[OperatorSessionRow.session_id])
        )

    async def seed_settings(
        self,
        session: AsyncSession,
        scenario_id: ScenarioId,
        now_ms: int,
    ) -> None:
        defaults = self.default_settings(scenario_id)
        await session.execute(
            sqlite_insert(StoreSettingsRow)
            .values(
                scenario_id=scenario_id,
                reconciliation_window_seconds=defaults.reconciliation_window_seconds,
                low_confidence_threshold=defaults.low_confidence_threshold,
                shopper_sim_enabled=defaults.shopper_sim_enabled,
                updated_at_ms=now_ms,
            )
            .on_conflict_do_nothing(index_elements=[StoreSettingsRow.scenario_id])
        )

    async def get_settings(self, session: AsyncSession, scenario_id: ScenarioId) -> StoreSettings:
        row = await session.get(StoreSettingsRow, scenario_id)
        if row is None:
            return self.default_settings(scenario_id)
        return row.to_schema()

    async def update_settings(
        self,
        session: AsyncSession,
        request: UpdateStoreSettingsRequest,
        now_ms: int,
    ) -> StoreSettings:
        next_settings = StoreSettings(
            scenario_id=request.scenario_id,
            reconciliation_window_seconds=request.reconciliation_window_seconds,
            low_confidence_threshold=request.low_confidence_threshold,
            shopper_sim_enabled=request.shopper_sim_enabled,
            updated_at_ms=now_ms,
        )
        stmt = sqlite_insert(StoreSettingsRow).values(
            scenario_id=next_settings.scenario_id,
            reconciliation_window_seconds=next_settings.reconciliation_window_seconds,
            low_confidence_threshold=next_settings.low_confidence_threshold,
            shopper_sim_enabled=next_settings.shopper_sim_enabled,
            updated_at_ms=next_settings.updated_at_ms,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[StoreSettingsRow.scenario_id],
            set_={
                "reconciliation_window_seconds": stmt.excluded.reconciliation_window_seconds,
                "low_confidence_threshold": stmt.excluded.low_confidence_threshold,
                "shopper_sim_enabled": stmt.excluded.shopper_sim_enabled,
                "updated_at_ms": stmt.excluded.updated_at_ms,
            },
        )
        await session.execute(stmt)
        return next_settings

    async def get_session(self, session: AsyncSession) -> OperatorSession:
        row = await session.get(OperatorSessionRow, "default")
        if row is None:
            return self.default_session()
        return row.to_schema()

    async def update_session(
        self,
        session: AsyncSession,
        request: UpdateSessionRequest,
        now_ms: int,
    ) -> OperatorSession:
        next_session = OperatorSession(
            session_id="default",
            operator_name=request.operator_name.strip() or "Operador Turno",
            role=request.role,
            store_name=request.store_name.strip() or self._catalog.store_name,
            active=request.active,
            updated_at_ms=now_ms,
        )
        stmt = sqlite_insert(OperatorSessionRow).values(
            session_id=next_session.session_id,
            operator_name=next_session.operator_name,
            role=next_session.role,
            store_name=next_session.store_name,
            active=next_session.active,
            updated_at_ms=next_session.updated_at_ms,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[OperatorSessionRow.session_id],
            set_={
                "operator_name": stmt.excluded.operator_name,
                "role": stmt.excluded.role,
                "store_name": stmt.excluded.store_name,
                "active": stmt.excluded.active,
                "updated_at_ms": stmt.excluded.updated_at_ms,
            },
        )
        await session.execute(stmt)
        return next_session
