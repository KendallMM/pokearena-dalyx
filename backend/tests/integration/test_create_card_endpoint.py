"""POST /admin/cartas con la lógica real y dobles en la persistencia."""

from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy.exc import OperationalError

from app.business.shared.errors import ServiceUnavailableError
from tests.conftest import assert_error_response
from tests.unit.image_helpers import make_image

FORM = {
    "name": "Charmander",
    "cost": "3",
    "power": "5",
    "card_type": "FUE",
    "rarity": "COMMON",
    "ability": "HAB-000",
}


def _post(client, token, form=None, image=..., key="op-1", **extra_headers):
    headers = {"Authorization": f"Bearer {token}", **extra_headers}
    if key is not None:
        headers["Idempotency-Key"] = key
    files = None
    if image is ...:
        image = make_image(600, 840)
    if image is not None:
        files = {"image": ("carta.png", image, "image/png")}
    return client.post(
        "/admin/cartas",
        data=form if form is not None else FORM,
        files=files,
        headers=headers,
    )


def test_without_credentials_returns_401(client) -> None:
    response = client.post("/admin/cartas", data=FORM)
    assert response.status_code == 401
    assert response.json()["code"] == "not_authenticated"


def test_without_admin_role_returns_403_and_saves_nothing(
    client, make_token, image_store
) -> None:
    response = _post(client, make_token(role="player"))
    assert response.status_code == 403
    assert response.json()["code"] == "permission_denied"
    assert image_store.saved == {}


def test_creates_card_and_returns_202_with_code(client, make_token) -> None:
    response = _post(client, make_token())
    assert response.status_code == 202
    assert response.json() == {
        "code": "PKA-FUE-001",
        "status": "pending_thumbnail",
        "message": "Carta en proceso",
    }


def test_repeating_the_operation_returns_stored_response_without_new_card(
    client, make_token, card_repository, image_store
) -> None:
    token = make_token()
    first = _post(client, token)
    second = _post(client, token)
    assert second.status_code == 202
    assert second.json() == first.json()
    assert second.headers["Idempotent-Replayed"] == "true"
    assert len(card_repository.added) == 1  # no se crea otra carta ni se gasta código
    assert len(image_store.saved) == 1


def test_a_new_operation_gets_the_next_code(client, make_token) -> None:
    token = make_token()
    codes = [_post(client, token, key=k).json()["code"] for k in ["a", "b"]]
    assert codes == ["PKA-FUE-001", "PKA-FUE-002"]


def test_missing_operation_id_returns_400(client, make_token) -> None:
    response = _post(client, make_token(), key=None)
    assert response.status_code == 400
    assert response.json()["field"] == "Idempotency-Key"


def test_invalid_values_return_400_naming_the_field(
    client, make_token, image_store, card_repository
) -> None:
    cases = {
        "cost": {**FORM, "cost": "11"},
        "power": {**FORM, "power": "-21"},
        "card_type": {**FORM, "card_type": "XXX"},
        "rarity": {**FORM, "rarity": "MYTHIC"},
        "ability": {**FORM, "ability": "HAB-404"},
        "name": {**FORM, "name": " "},
    }
    for index, (field, form) in enumerate(cases.items()):
        response = _post(client, make_token(), form=form, key=f"k{index}")
        assert response.status_code == 400, field
        assert response.json()["field"] == field
    assert image_store.saved == {} and card_repository.added == []


def test_non_numeric_cost_returns_400_naming_the_field(client, make_token) -> None:
    response = _post(client, make_token(), form={**FORM, "cost": "abc"})
    assert response.status_code == 400
    assert response.json()["field"] == "cost"


def test_missing_ability_asks_to_choose_one(client, make_token) -> None:
    form = {k: v for k, v in FORM.items() if k != "ability"}
    response = _post(client, make_token(), form=form)
    assert response.status_code == 400
    assert response.json()["field"] == "ability"
    assert "Sin Habilidad" in response.json()["message"]


def test_missing_image_returns_400(client, make_token) -> None:
    response = _post(client, make_token(), image=None)
    assert response.status_code == 400
    assert response.json()["field"] == "image"


def test_invalid_images_return_400_and_card_is_not_saved(
    client, make_token, card_repository, image_store
) -> None:
    bad_images = {
        "formato": make_image(600, 840, "GIF"),
        "proporción": make_image(840, 600),
        "resolución": make_image(500, 700),
        "no imagen": b"hola",
    }
    for index, (reason, data) in enumerate(bad_images.items()):
        response = _post(client, make_token(), image=data, key=f"i{index}")
        assert response.status_code == 400, reason
        assert response.json()["field"] == "image", reason
    assert card_repository.added == [] and image_store.saved == {}


def test_image_over_5_mb_returns_400(client, make_token) -> None:
    response = _post(client, make_token(), image=b"x" * (5 * 1024 * 1024 + 10))
    assert response.status_code == 400
    assert "5 MB" in response.json()["message"]


def test_failed_request_can_be_retried_with_the_same_operation_id(
    client, make_token
) -> None:
    token = make_token()
    bad = _post(client, token, form={**FORM, "cost": "99"}, key="same")
    good = _post(client, token, key="same")
    assert bad.status_code == 400
    assert good.status_code == 202


def test_openapi_documents_the_endpoint(client) -> None:
    operation = client.app.openapi()["paths"]["/admin/cartas"]["post"]
    assert {"202", "400", "401", "403", "409"} <= set(operation["responses"])


# --- Errores y logs de 2.1.1 Crear carta --------------------------------------------


OPERATION_KEY = "op-secreta-2-1-1"


def _mysql_down() -> ServiceUnavailableError:
    error = ServiceUnavailableError("No se pudo guardar la carta. Reintenta.")
    error.__cause__ = OperationalError(
        "INSERT INTO cards (name) VALUES (%s)", ("Charmander",), Exception("caída")
    )
    return error


def test_created_card_logs_card_created_with_the_request_correlation(
    client, make_token, logs
) -> None:
    response = _post(
        client,
        make_token(sub="admin-1"),
        key=OPERATION_KEY,
        **{"X-Correlation-ID": "c-1"},
    )
    assert response.status_code == 202
    created = logs.one("card_created")
    assert created["level"] == "INFO"
    assert created["correlation_id"] == "c-1"
    assert created["context"]["card_code"] == "PKA-FUE-001"
    access = logs.one("http_request_completed")["context"]
    assert (access["path"], access["status_code"], access["user_id"]) == (
        "/admin/cartas",
        202,
        "admin-1",
    )
    logs.assert_hidden(OPERATION_KEY)


def test_replayed_operation_logs_idempotent_replay_without_the_key(
    client, make_token, logs
) -> None:
    token = make_token()
    _post(client, token, key=OPERATION_KEY)
    replay = _post(client, token, key=OPERATION_KEY)
    assert replay.headers["Idempotent-Replayed"] == "true"
    entry = logs.one("idempotent_replay")
    assert entry["level"] == "INFO"
    assert entry["context"]["status_code"] == 202
    assert len(logs.by_event("card_created")) == 1
    logs.assert_hidden(OPERATION_KEY, token)


def test_invalid_card_is_400_and_only_the_access_line_is_logged(
    client, make_token, logs
) -> None:
    response = _post(client, make_token(), form={**FORM, "cost": "11"})
    body = assert_error_response(response, 400, "validation_failed")
    assert body["field"] == "cost"
    assert logs.at_least("WARNING") == []
    assert logs.by_event("card_created") == []
    assert logs.one("http_request_completed")["context"]["status_code"] == 400


def test_mysql_down_compensates_the_image_and_logs_the_cause(
    client, make_token, card_repository, image_store, logs
) -> None:
    card_repository.fail_with = _mysql_down()
    response = _post(client, make_token(), **{"X-Correlation-ID": "c-503"})
    assert_error_response(response, 503, "service_unavailable")
    assert image_store.deleted == ["img-1"]
    compensated = logs.one("image_compensated")
    assert compensated["level"] == "INFO"
    assert compensated["correlation_id"] == "c-503"
    warning = logs.one("dependency_unavailable")
    assert warning["context"]["dependency"] == "mysql"
    assert warning["context"]["cause_type"] == "OperationalError"
    assert logs.at_least("ERROR") == []
    logs.assert_hidden("INSERT INTO cards")


def test_failed_compensation_is_an_error_with_the_orphan_image(
    client, make_token, card_repository, image_store, logs
) -> None:
    card_repository.fail_with = _mysql_down()
    image_store.fail_delete = True
    response = _post(client, make_token(), **{"X-Correlation-ID": "c-orphan"})
    assert_error_response(response, 503, "service_unavailable")
    (error,) = logs.at_least("ERROR")
    assert error["context"]["event"] == "orphan_image_cleanup_failed"
    assert error["context"]["image_id"] == "img-1"
    assert error["correlation_id"] == "c-orphan"
    assert error["exception"]["type"] == "RuntimeError"


def test_redis_down_after_creating_the_card_warns_about_the_stored_response(
    client, make_token, store, logs, monkeypatch
) -> None:
    def fail(*args, **kwargs):
        raise ServiceUnavailableError("No se pudo guardar.") from RedisConnectionError()

    monkeypatch.setattr(store, "save", fail)
    response = _post(client, make_token(), key=OPERATION_KEY)
    assert_error_response(response, 503, "service_unavailable")
    assert logs.one("card_created")["level"] == "INFO"
    assert logs.one("idempotency_store_failed_after_commit")["level"] == "WARNING"
    assert logs.one("dependency_unavailable")["context"]["dependency"] == "redis"
    logs.assert_hidden(OPERATION_KEY)
