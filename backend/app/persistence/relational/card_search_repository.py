"""Consulta de cartas para la búsqueda, sobre MySQL."""

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, aliased, sessionmaker

from app.business.catalog.content.cards.models import CardStatus
from app.business.catalog.references.models import Ability, CardType, Rarity
from app.business.catalog.search.models import CardCriteria, CardSummary
from app.business.shared.errors import ServiceUnavailableError
from app.persistence.relational.models import (
    AbilityRow,
    CardRow,
    CardTypeRow,
    RarityRow,
)


def _escape_like(text: str) -> str:
    """Para que % y _ del texto buscado se tomen como letras y no como comodines."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class SqlCardSearchRepository:
    """Implementa el puerto CardSearchRepository."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def search(
        self, criteria: CardCriteria, after_id: int, limit: int
    ) -> list[CardSummary]:
        affected = aliased(CardTypeRow)
        statement = (
            select(CardRow, CardTypeRow, RarityRow, AbilityRow, affected.code)
            .join(CardTypeRow, CardRow.card_type_id == CardTypeRow.id)
            .join(RarityRow, CardRow.rarity_id == RarityRow.id)
            .join(AbilityRow, CardRow.ability_id == AbilityRow.id)
            .outerjoin(affected, AbilityRow.affected_card_type_id == affected.id)
            # Paginación por cursor: estable aunque se creen cartas durante el recorrido.
            .where(CardRow.id > after_id)
            .order_by(CardRow.id)
            .limit(limit)
        )
        # Cada criterio activo se suma con AND: el resultado cumple todos a la vez.
        if criteria.code:
            statement = statement.where(CardRow.code == criteria.code)
        if criteria.search_name:
            pattern = f"%{_escape_like(criteria.search_name)}%"
            statement = statement.where(CardRow.search_name.like(pattern, escape="\\"))
        if criteria.cost_min is not None:
            statement = statement.where(CardRow.cost >= criteria.cost_min)
        if criteria.cost_max is not None:
            statement = statement.where(CardRow.cost <= criteria.cost_max)
        if criteria.power_min is not None:
            statement = statement.where(CardRow.power >= criteria.power_min)
        if criteria.power_max is not None:
            statement = statement.where(CardRow.power <= criteria.power_max)
        if criteria.card_type:
            statement = statement.where(CardTypeRow.code == criteria.card_type)
        if criteria.rarity:
            statement = statement.where(RarityRow.code == criteria.rarity)
        if criteria.ability:
            statement = statement.where(AbilityRow.code == criteria.ability)
        if criteria.only_available:
            statement = statement.where(CardRow.status == CardStatus.AVAILABLE.value)
        if criteria.card_ids is not None:
            if not criteria.card_ids:
                return []
            statement = statement.where(CardRow.id.in_(criteria.card_ids))

        try:
            with self._session_factory() as session:
                return self._summaries(session, statement)
        except SQLAlchemyError as exc:
            raise ServiceUnavailableError(
                "No se pudieron consultar las cartas. Reintenta."
            ) from exc

    @staticmethod
    def _summaries(session: Session, statement) -> list[CardSummary]:
        """Convierte las filas de la consulta en resúmenes de carta."""
        return [
            CardSummary(
                id=card.id,
                code=card.code,
                name=card.name,
                cost=card.cost,
                power=card.power,
                card_type=CardType(code=card_type.code, name=card_type.name),
                rarity=Rarity(code=rarity.code, name=rarity.name),
                ability=Ability(
                    code=ability.code,
                    name=ability.name,
                    affected_card_type=affected_code,
                ),
                status=CardStatus(card.status),
                thumbnail_attempts=card.thumbnail_attempts,
            )
            for card, card_type, rarity, ability, affected_code in session.execute(
                statement
            )
        ]

    def find_ids_by_codes(self, codes: list[str]) -> dict[str, int]:
        statement = select(CardRow.code, CardRow.id).where(CardRow.code.in_(codes))
        try:
            with self._session_factory() as session:
                return {code: card_id for code, card_id in session.execute(statement)}
        except SQLAlchemyError as exc:
            raise ServiceUnavailableError(
                "No se pudieron consultar las cartas. Reintenta."
            ) from exc

    def find_image_id(self, code: str, only_available: bool = False) -> str | None:
        statement = select(CardRow.image_id).where(CardRow.code == code)
        if only_available:
            statement = statement.where(CardRow.status == CardStatus.AVAILABLE.value)
        try:
            with self._session_factory() as session:
                return session.scalars(statement).first()
        except SQLAlchemyError as exc:
            raise ServiceUnavailableError(
                "No se pudo consultar la imagen de la carta. Reintenta."
            ) from exc
