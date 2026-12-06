"""MongoDB o MySQL sin respuesta: los adaptadores responden 503 (ServiceUnavailableError).

Cubre el feedback del profesor sobre crear carta y ubicación: si MongoDB falla al
guardar la imagen, la API responde 503 y en MySQL no queda ningún registro.
"""

from datetime import datetime, timezone

import mongomock
import pytest
from fastapi.testclient import TestClient
from pymongo.errors import ServerSelectionTimeoutError
from sqlalchemy import func, select

from app.business.catalog.content.cards.card_service import CardService
from app.business.catalog.content.cards.models import CardStatus, NewCard
from app.business.catalog.content.locations.location_service import LocationService
from app.business.catalog.content.locations.models import (
    ExtraEnergyMode,
    LocationStatus,
    NewLocation,
)
from app.business.catalog.references.reference_service import ReferenceService
from app.business.catalog.search.models import CardCriteria
from app.business.image_processing.image_processor import ImageProcessor
from app.business.image_processing.models import ImageInfo, ProcessedImage
from app.business.shared.errors import ServiceUnavailableError
from app.composition import Container
from app.main import create_app
from app.persistence.documents.image_repository import MongoImageStore
from app.persistence.integrations.system_clock import SystemClock
from app.persistence.relational.card_repository import SqlCardRepository
from app.persistence.relational.card_search_repository import SqlCardSearchRepository
from app.persistence.relational.database import build_session_factory
from app.persistence.relational.location_repository import SqlLocationRepository
from app.persistence.relational.match_event_repository import SqlMatchEventRepository
from app.persistence.relational.match_repository import SqlMatchRepository
from app.persistence.relational.models import CardRow, LocationRow
from app.persistence.relational.reference_repository import SqlReferenceRepository
from app.persistence.relational.search_repository import SqlSearchRepository
from tests.builders import real_search_service
from tests.fakes import InMemoryIdempotencyStore
from tests.integration.test_create_card_endpoint import _post as post_card
from tests.integration.test_create_location_endpoint import _post as post_location
from tests.conftest import assert_error_response
from tests.integration.test_matchmaking import container_for

INFO = ImageInfo("PNG", "image/png", 600, 840, 4)
UNREACHABLE_DATABASE = "sqlite:////ruta/que/no/existe/pokearena.db"


class DownCollection:
    """Colección de MongoDB que no responde a ninguna operación."""

    def __getattr__(self, name):
        def fail(*args, **kwargs):
            raise ServerSelectionTimeoutError("MongoDB no responde")

        return fail


@pytest.mark.parametrize(
    "operation",
    [
        lambda store: store.save_original("card", b"x", INFO),
        lambda store: store.read_original("0" * 24),
        lambda store: store.save_thumbnail(
            "0" * 24, ProcessedImage(b"x", "image/png", 200, 280)
        ),
        lambda store: store.delete("0" * 24),
    ],
    ids=["save_original", "read_original", "save_thumbnail", "delete"],
)
def test_image_store_translates_mongo_failures_to_503(operation) -> None:
    with pytest.raises(ServiceUnavailableError):
        operation(MongoImageStore(DownCollection()))


def test_card_repository_responds_503_when_mysql_is_down() -> None:
    repository = SqlCardRepository(build_session_factory(UNREACHABLE_DATABASE))
    card = NewCard(
        name="Charmander",
        cost=3,
        power=5,
        card_type="FUE",
        rarity="COMMON",
        ability="HAB-000",
        image_id="abc123",
        status=CardStatus.PENDING_THUMBNAIL,
        search_name="charmander",
    )
    with pytest.raises(ServiceUnavailableError):
        repository.add(card)


def test_location_repository_responds_503_when_mysql_is_down() -> None:
    repository = SqlLocationRepository(build_session_factory(UNREACHABLE_DATABASE))
    location = NewLocation(
        name="Volcán",
        description="Un volcán activo",
        card_limit=3,
        extra_energy_mode=ExtraEnergyMode.FIXED,
        extra_energy_amount=1,
        effect_type=None,
        effect_parameters={},
        image_id="abc123",
        status=LocationStatus.PENDING_THUMBNAIL,
    )
    with pytest.raises(ServiceUnavailableError):
        repository.add(location)


def test_reference_repository_responds_503_when_mysql_is_down() -> None:
    repository = SqlReferenceRepository(build_session_factory(UNREACHABLE_DATABASE))
    with pytest.raises(ServiceUnavailableError):
        repository.list_card_types()


def _client(settings, validator, session_factory, image_collection) -> TestClient:
    images = mongomock.MongoClient().db["images"]
    store = MongoImageStore(image_collection)
    references = ReferenceService(SqlReferenceRepository(session_factory))
    cards = CardService(
        references,
        ImageProcessor(),
        store,
        SqlCardRepository(session_factory),
        SystemClock(),
    )
    locations = LocationService(
        references,
        ImageProcessor(),
        store,
        SqlLocationRepository(session_factory),
        SystemClock(),
    )
    app = create_app(
        Container(
            settings,
            validator,
            InMemoryIdempotencyStore(),
            references,
            cards,
            locations,
            real_search_service(session_factory, images, references),
        )
    )
    return TestClient(app)


def _count(session_factory, row) -> int:
    with session_factory() as session:
        return session.scalar(select(func.count()).select_from(row))


def test_create_card_with_mongo_down_returns_503_and_saves_no_card(
    settings, validator, make_token, session_factory
) -> None:
    client = _client(settings, validator, session_factory, DownCollection())
    response = post_card(client, make_token())
    assert response.status_code == 503
    assert response.json()["code"] == "service_unavailable"
    assert _count(session_factory, CardRow) == 0


def test_create_location_with_mongo_down_returns_503_and_saves_no_location(
    settings, validator, make_token, session_factory
) -> None:
    client = _client(settings, validator, session_factory, DownCollection())
    response = post_location(client, make_token())
    assert response.status_code == 503
    assert response.json()["code"] == "service_unavailable"
    assert _count(session_factory, LocationRow) == 0


# --- MySQL o MongoDB caídos → 503 con log WARNING (antes, algunos 500) --------------


NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _down_sessions():
    return build_session_factory(UNREACHABLE_DATABASE)


@pytest.mark.parametrize(
    "operation",
    [
        lambda s: SqlCardSearchRepository(s).search(CardCriteria(), 0, 10),
        lambda s: SqlCardSearchRepository(s).find_image_id("PKA-FUE-001"),
        lambda s: SqlMatchRepository(s).initial_state_for("m-1", "p-1"),
        lambda s: SqlMatchRepository(s).active("p-1"),
        lambda s: SqlMatchEventRepository(s).next_pending(None),
        lambda s: SqlSearchRepository(s).record_failure(("a", "b"), "x"),
        lambda s: SqlCardRepository(s).claim_pending_thumbnails(NOW, 1, 60),
        lambda s: SqlCardRepository(s).mark_available(1),
        lambda s: SqlCardRepository(s).register_thumbnail_failure(1, "E", NOW),
        lambda s: SqlLocationRepository(s).claim_pending_thumbnails(NOW, 1, 60),
        lambda s: SqlLocationRepository(s).mark_available(1),
        lambda s: SqlLocationRepository(s).register_thumbnail_failure(1, "E", NOW),
    ],
    ids=[
        "card_search.search",
        "card_search.find_image_id",
        "match.initial_state_for",
        "match.active",
        "match_event.next_pending",
        "search.record_failure",
        "card.claim_pending_thumbnails",
        "card.mark_available",
        "card.register_thumbnail_failure",
        "location.claim_pending_thumbnails",
        "location.mark_available",
        "location.register_thumbnail_failure",
    ],
)
def test_repositories_that_leaked_sqlalchemy_errors_now_raise_503(operation) -> None:
    with pytest.raises(ServiceUnavailableError) as raised:
        operation(_down_sessions())
    assert raised.value.__cause__ is not None


@pytest.mark.parametrize(
    "role, path",
    [
        ("content_admin", "/admin/cartas"),
        ("content_admin", "/admin/cartas/PKA-FUE-001/imagen"),
        ("player", "/v1/cartas/PKA-FUE-001/imagen"),
        ("player", "/v1/partidas/00000000-0000-0000-0000-000000000000"),
        (
            "player",
            "/v1/partidas/00000000-0000-0000-0000-000000000000/ubicaciones/1/imagen",
        ),
    ],
)
def test_mysql_down_routes_that_returned_500_now_return_503(
    settings, make_token, logs, role, path
) -> None:
    api = TestClient(create_app(container_for(settings, _down_sessions())))
    response = api.get(
        path,
        headers={
            "Authorization": f"Bearer {make_token(role=role)}",
            "X-Correlation-ID": "mysql-down",
        },
    )
    body = assert_error_response(response, 503, "service_unavailable")
    assert body["correlation_id"] == "mysql-down"
    warning = logs.one("dependency_unavailable")
    assert warning["level"] == "WARNING"
    assert warning["correlation_id"] == "mysql-down"
    assert warning["context"]["dependency"] == "mysql"
    assert warning["context"]["cause_type"] == "OperationalError"
    assert logs.at_least("ERROR") == []
    for secret in ("SELECT", "ruta/que/no/existe"):
        assert secret not in logs.text and secret not in response.text


def test_mongo_down_on_create_card_logs_a_mongodb_warning(
    settings, validator, session_factory, make_token, logs
) -> None:
    client = _client(settings, validator, session_factory, DownCollection())
    response = post_card(client, make_token(), **{"X-Correlation-ID": "mongo-down"})
    assert_error_response(response, 503, "service_unavailable")
    warning = logs.one("dependency_unavailable")
    assert warning["correlation_id"] == "mongo-down"
    assert warning["context"]["dependency"] == "mongodb"
    assert warning["context"]["cause_type"] == "ServerSelectionTimeoutError"
    assert logs.by_event("card_created") == []
