"""Repositorio de ubicaciones sobre MySQL."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta

from sqlalchemy import or_, select, update
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.orm import Session, sessionmaker

from app.business.catalog.content.locations.models import (
    LocationStatus,
    NewLocation,
    PendingLocation,
    StoredLocation,
)
from app.business.catalog.thumbnails import MAX_ERROR_LENGTH, ONE_ATTEMPT
from app.business.shared.errors import ServiceUnavailableError
from app.business.shared.ports import Transaction
from app.persistence.relational.transactions import session_of
from app.persistence.relational.database import naive_utc
from app.persistence.relational.models import LocationEffectTypeRow, LocationRow


class SqlLocationRepository:
    """Implementa el puerto LocationRepository."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def match_versions(self, tx: Transaction) -> list[dict]:
        query = (
            select(
                LocationRow.id,
                LocationRow.name,
                LocationRow.description,
                LocationRow.card_limit,
                LocationRow.extra_energy_mode,
                LocationRow.extra_energy_amount,
                LocationRow.effect_parameters,
                LocationRow.image_id,
                LocationEffectTypeRow.code.label("effect_type"),
            )
            .outerjoin(
                LocationEffectTypeRow,
                LocationRow.effect_type_id == LocationEffectTypeRow.id,
            )
            .where(LocationRow.status == LocationStatus.AVAILABLE.value)
            .order_by(LocationRow.id)
        )
        return [dict(row) for row in session_of(tx).execute(query).mappings()]

    def add(self, location: NewLocation) -> StoredLocation:
        """Guarda la ubicación. Si MySQL no responde, responde 503 sin guardar nada."""
        try:
            return self._insert(location)
        except (DBAPIError, PoolTimeoutError) as exc:
            # Errores de MySQL: conexión, motor o pool sin conexiones libres. Los
            # errores del dominio se propagan sin cambio.
            raise ServiceUnavailableError(
                "No se pudo guardar la ubicación. Reintenta."
            ) from exc

    def _insert(self, location: NewLocation) -> StoredLocation:
        with self._session_factory.begin() as session:
            effect_type_id = None
            if location.effect_type is not None:
                effect_type_id = session.scalars(
                    select(LocationEffectTypeRow.id).where(
                        LocationEffectTypeRow.code == location.effect_type
                    )
                ).one()
            row = LocationRow(
                name=location.name,
                description=location.description,
                card_limit=location.card_limit,
                extra_energy_mode=location.extra_energy_mode.value,
                extra_energy_amount=location.extra_energy_amount,
                effect_type_id=effect_type_id,
                effect_parameters=location.effect_parameters,
                image_id=location.image_id,
                status=location.status.value,
            )
            session.add(row)
            session.flush()
            return StoredLocation(id=row.id, status=LocationStatus(row.status))

    def claim_pending_thumbnails(
        self, now: datetime, limit: int, lease_seconds: int
    ) -> list[PendingLocation]:
        """Reserva ubicaciones pendientes con un UPDATE condicional por cada una: si
        otra instancia ya la tomó, el UPDATE no cambia ninguna fila y se salta."""
        now_utc = naive_utc(now)
        lease_until = now_utc + timedelta(seconds=lease_seconds)
        free = or_(
            LocationRow.thumbnail_claimed_until.is_(None),
            LocationRow.thumbnail_claimed_until <= now_utc,
        )
        pending = LocationStatus.PENDING_THUMBNAIL.value
        claimed: list[PendingLocation] = []
        with self._tracking_session() as session:
            candidates = session.execute(
                select(
                    LocationRow.id,
                    LocationRow.image_id,
                    LocationRow.thumbnail_attempts,
                )
                .where(LocationRow.status == pending, free)
                .order_by(LocationRow.id)
                .limit(limit)
            ).all()
            for location_id, image_id, attempts in candidates:
                result = session.execute(
                    update(LocationRow)
                    .where(
                        LocationRow.id == location_id,
                        LocationRow.status == pending,
                        free,
                    )
                    .values(thumbnail_claimed_until=lease_until)
                )
                if result.rowcount == 1:
                    claimed.append(
                        PendingLocation(
                            id=location_id, image_id=image_id, attempts=attempts
                        )
                    )
        return claimed

    def mark_available(self, location_id: int) -> None:
        with self._tracking_session() as session:
            session.execute(
                update(LocationRow)
                .where(
                    LocationRow.id == location_id,
                    LocationRow.status == LocationStatus.PENDING_THUMBNAIL.value,
                )
                .values(
                    status=LocationStatus.AVAILABLE.value,
                    thumbnail_claimed_until=None,
                    thumbnail_last_error=None,
                )
            )

    def register_thumbnail_failure(
        self, location_id: int, error: str, retry_at: datetime
    ) -> None:
        with self._tracking_session() as session:
            session.execute(
                update(LocationRow)
                .where(LocationRow.id == location_id)
                .values(
                    thumbnail_attempts=LocationRow.thumbnail_attempts + ONE_ATTEMPT,
                    thumbnail_last_error=error[:MAX_ERROR_LENGTH],
                    thumbnail_claimed_until=naive_utc(retry_at),
                )
            )

    @contextmanager
    def _tracking_session(self) -> Iterator[Session]:
        """Transacción del seguimiento de miniaturas; si MySQL falla, 503 del dominio."""
        try:
            with self._session_factory.begin() as session:
                yield session
        except SQLAlchemyError as exc:
            raise ServiceUnavailableError(
                "No se pudo actualizar el seguimiento de miniaturas."
            ) from exc
