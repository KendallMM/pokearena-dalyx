"""API Gateway: autenticación, rol, idempotencia, contrato de error y correlación."""

import asyncio
import json
import re

import httpx
import pytest
from sqlalchemy.exc import OperationalError

from app.business.shared.errors import RateLimitError, ServiceUnavailableError
from app.observability.logging import correlation_id_var
from tests.conftest import SECRET  # noqa: F401

BODY = {"name": "Charmander", "cost": 3}


def _headers(token: str, key: str | None = "op-1") -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if key is not None:
        headers["Idempotency-Key"] = key
    return headers


def test_health_is_public(client) -> None:
    assert client.get("/health").json() == {"status": "ok"}


def test_no_credentials_returns_401(client, handler_calls) -> None:
    response = client.post("/test/things", json=BODY, headers={"Idempotency-Key": "a"})
    assert response.status_code == 401
    assert response.json()["code"] == "not_authenticated"
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert handler_calls == []


def test_invalid_token_returns_401(client) -> None:
    response = client.post("/test/things", json=BODY, headers=_headers("basura"))
    assert response.status_code == 401
    assert response.json()["code"] == "not_authenticated"


def test_authenticated_without_admin_role_returns_403(client, make_token) -> None:
    response = client.post(
        "/test/things", json=BODY, headers=_headers(make_token(role="player"))
    )
    assert response.status_code == 403
    assert response.json()["code"] == "permission_denied"


def test_401_and_403_are_distinct_errors(client, make_token) -> None:
    no_session = client.post("/test/things", json=BODY)
    no_role = client.post(
        "/test/things", json=BODY, headers=_headers(make_token(role="player"))
    )
    assert no_session.json()["code"] != no_role.json()["code"]


def test_session_and_role_are_checked_before_the_idempotency_key(
    client, store, make_token
) -> None:
    """Sin sesión no se puede conocer si una operación ya existe."""
    store.data["user-1:POST:/test/things:op-1"] = object()  # type: ignore[assignment]
    response = client.post(
        "/test/things", json=BODY, headers={"Idempotency-Key": "op-1"}
    )
    assert response.status_code == 401


def test_new_request_is_processed_and_response_stored(
    client, store, make_token, handler_calls
) -> None:
    response = client.post("/test/things", json=BODY, headers=_headers(make_token()))
    assert response.status_code == 202
    assert response.json() == {"id": 1, "name": "Charmander"}
    assert handler_calls == ["Charmander"]
    assert len(store.data) == 1
    assert store.saved_ttls == [86400]


def test_repeated_request_returns_stored_response_without_reprocessing(
    client, make_token, handler_calls
) -> None:
    headers = _headers(make_token())
    first = client.post("/test/things", json=BODY, headers=headers)
    second = client.post("/test/things", json=BODY, headers=headers)
    assert second.status_code == 202
    assert second.json() == first.json()
    assert second.headers["Idempotent-Replayed"] == "true"
    assert handler_calls == ["Charmander"]  # el endpoint corrió una sola vez


def test_same_key_from_another_user_is_not_a_replay(
    client, make_token, handler_calls
) -> None:
    client.post("/test/things", json=BODY, headers=_headers(make_token(sub="a")))
    other = client.post(
        "/test/things", json=BODY, headers=_headers(make_token(sub="b"))
    )
    assert "Idempotent-Replayed" not in other.headers
    assert len(handler_calls) == 2


def test_missing_idempotency_key_returns_400(client, make_token) -> None:
    response = client.post(
        "/test/things", json=BODY, headers=_headers(make_token(), key=None)
    )
    assert response.status_code == 400
    assert response.json()["field"] == "Idempotency-Key"


def test_invalid_field_returns_400_with_field_name(client, make_token) -> None:
    response = client.post(
        "/test/things", json={"name": "X", "cost": 11}, headers=_headers(make_token())
    )
    assert response.status_code == 400
    assert response.json()["code"] == "validation_failed"
    assert response.json()["field"] == "cost"


def test_failed_request_is_not_stored(client, store, make_token) -> None:
    client.post(
        "/test/things", json={"name": "X", "cost": 99}, headers=_headers(make_token())
    )
    assert store.data == {}


def test_unexpected_error_uses_contract_and_hides_details(client) -> None:
    response = client.get("/test/boom")
    body = response.json()
    assert response.status_code == 500
    assert body["code"] == "internal_error"
    assert "sensibles" not in response.text


def test_correlation_id_is_echoed_and_in_error_body(client) -> None:
    response = client.post(
        "/test/things", json=BODY, headers={"X-Correlation-ID": "abc-123"}
    )
    assert response.headers["X-Correlation-ID"] == "abc-123"
    assert response.json()["correlation_id"] == "abc-123"


def test_correlation_id_is_generated_when_missing(client) -> None:
    response = client.get("/health")
    assert len(response.headers["X-Correlation-ID"]) >= 16


# --- Logging y contrato de error --------------------------------

ERROR_FIELDS = {"code", "message", "field", "correlation_id"}
GENERATED_ID = re.compile(r"^[0-9a-f]{32}$")


def _assert_error_contract(response, status: int, code: str) -> dict:
    body = response.json()
    assert response.status_code == status
    assert set(body) == ERROR_FIELDS
    assert body["code"] == code
    assert body["correlation_id"] == response.headers["X-Correlation-ID"]
    return body


@pytest.mark.parametrize(
    "raw",
    ["con espacios", "a" * 65, "x;DROP TABLE", "ñandú".encode("latin-1"), ""],
)
def test_invalid_correlation_id_is_replaced(client, raw) -> None:
    response = client.get("/health", headers={"X-Correlation-ID": raw})
    assert response.status_code == 200
    assert GENERATED_ID.fullmatch(response.headers["X-Correlation-ID"])


def test_valid_correlation_id_formats_are_kept(client) -> None:
    for value in ("a", "web.1_2-3", "Z" * 64):
        response = client.get("/health", headers={"X-Correlation-ID": value})
        assert response.headers["X-Correlation-ID"] == value


def test_unknown_route_returns_404_with_error_response(client) -> None:
    response = client.get("/no-existe")
    _assert_error_contract(response, 404, "not_found")


def test_wrong_method_returns_405_with_error_response(client) -> None:
    response = client.get("/test/things")
    _assert_error_contract(response, 405, "method_not_allowed")
    assert "POST" in response.headers["Allow"]


def test_unmatched_paths_do_not_log_request_values(client, logs) -> None:
    @client.app.get("/test/items/{item_id}")
    def item(item_id: str) -> dict:
        return {"id": item_id}

    missing = client.get("/no-existe/ana@example.com?private=marker")
    _assert_error_contract(missing, 404, "not_found")
    arbitrary = client.delete("/other-private-path/ana@example.com")
    _assert_error_contract(arbitrary, 404, "not_found")
    wrong_method = client.delete("/test/items/ana@example.com")
    _assert_error_contract(wrong_method, 405, "method_not_allowed")
    assert "GET" in wrong_method.headers["Allow"]

    entries = logs.by_event("http_request_completed")
    assert [entry["context"]["status_code"] for entry in entries] == [404, 404, 405]
    assert [entry["context"]["path"] for entry in entries] == ["<unmatched>"] * 3
    logs.assert_hidden("ana@example.com", "private=marker", "other-private-path")


def test_500_logs_exactly_once_with_the_response_correlation_id(client, logs) -> None:
    response = client.get("/test/boom", headers={"X-Correlation-ID": "req-500"})
    body = _assert_error_contract(response, 500, "internal_error")
    errors = [e for e in logs.entries if e["level"] in ("ERROR", "CRITICAL")]
    assert len(errors) == 1
    (error,) = errors
    assert error["correlation_id"] == body["correlation_id"] == "req-500"
    assert error["exception"]["type"] == "RuntimeError"
    assert error["context"]["path"] == "/test/boom"
    (access,) = logs.by_event("http_request_completed")
    assert access["context"]["status_code"] == 500
    assert access["correlation_id"] == "req-500"


def test_503_logs_a_warning_with_cause_type_and_without_sql(client, logs) -> None:
    @client.app.get("/test/db-down")
    def db_down() -> None:
        cause = OperationalError(
            "SELECT * FROM users WHERE email = %s",
            ("ash@example.com",),
            Exception("Can't connect to MySQL server"),
        )
        raise ServiceUnavailableError("La base de datos no responde.") from cause

    response = client.get("/test/db-down", headers={"X-Correlation-ID": "req-503"})
    _assert_error_contract(response, 503, "service_unavailable")
    (warning,) = logs.by_event("dependency_unavailable")
    assert warning["level"] == "WARNING"
    assert warning["correlation_id"] == "req-503"
    assert warning["context"]["cause_type"] == "OperationalError"
    assert warning["context"]["dependency"] == "mysql"
    assert warning["context"]["path"] == "/test/db-down"
    everything = "\n".join(logs.lines)
    assert "SELECT" not in everything
    assert "ash@example.com" not in everything


def test_429_includes_retry_after_and_logs_a_warning(client, logs) -> None:
    @client.app.get("/test/limited")
    def limited() -> None:
        raise RateLimitError("Demasiadas solicitudes.", retry_after_seconds=60)

    response = client.get("/test/limited")
    _assert_error_contract(response, 429, "rate_limit_exceeded")
    assert response.headers["Retry-After"] == "60"
    (warning,) = logs.by_event("rate_limited")
    assert warning["level"] == "WARNING"
    assert warning["context"]["retry_after_seconds"] == 60
    assert warning["context"]["path"] == "/test/limited"


def test_401_logs_a_warning_with_reason_and_no_token(client, logs) -> None:
    client.post("/test/things", json=BODY, headers=_headers("basura.token.raro"))
    client.post("/test/things", json=BODY)
    rejections = logs.by_event("authentication_rejected")
    reasons = [e["context"]["reason"] for e in rejections]
    assert reasons == ["invalid_token", "missing_credentials"]
    assert [entry["context"]["path"] for entry in rejections] == ["/test/things"] * 2
    assert "basura.token.raro" not in "\n".join(logs.lines)


def test_access_line_has_parameterized_path_status_and_user(
    client, make_token, logs
) -> None:
    @client.app.get("/test/items/{item_id}")
    def item(item_id: int) -> dict:
        return {"id": item_id}

    client.post("/test/things", json=BODY, headers=_headers(make_token(sub="user-42")))
    client.get("/test/items/7?secreto=valor")
    first, second = logs.by_event("http_request_completed")
    assert first["level"] == "INFO"
    assert first["context"]["method"] == "POST"
    assert first["context"]["path"] == "/test/things"
    assert first["context"]["status_code"] == 202
    assert first["context"]["user_id"] == "user-42"
    assert isinstance(first["context"]["duration_ms"], float)
    assert second["context"]["path"] == "/test/items/{item_id}"
    assert "user_id" not in second["context"]
    assert "secreto" not in "\n".join(logs.lines)


def test_polled_routes_log_access_at_debug(client, logs) -> None:
    client.get("/health")
    (access,) = logs.by_event("http_request_completed")
    assert access["level"] == "DEBUG"


def test_openapi_does_not_announce_422_and_documents_400(client) -> None:
    schema = client.get("/openapi.json").json()
    text = json.dumps(schema)
    assert '"422"' not in text
    assert "HTTPValidationError" not in text
    error_ref = {"$ref": "#/components/schemas/ErrorResponse"}
    for path, operations in schema["paths"].items():
        for operation in operations.values():
            for status, response in operation["responses"].items():
                if status == "400":
                    assert (
                        response["content"]["application/json"]["schema"] == error_ref
                    ), path
    things = schema["paths"]["/test/things"]["post"]["responses"]
    assert "400" in things
    assert "ErrorResponse" in schema["components"]["schemas"]


def test_correlation_id_is_isolated_between_concurrent_requests(client) -> None:
    @client.app.get("/test/whoami")
    async def whoami() -> dict:
        before = correlation_id_var.get()
        await asyncio.sleep(0.02)  # cede el control a las demás solicitudes
        return {"before": before, "after": correlation_id_var.get()}

    async def run_all() -> list[tuple[str, httpx.Response]]:
        transport = httpx.ASGITransport(app=client.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as http:
            ids = [f"req-{n}" for n in range(20)]
            responses = await asyncio.gather(
                *(
                    http.get("/test/whoami", headers={"X-Correlation-ID": cid})
                    for cid in ids
                )
            )
            return list(zip(ids, responses))

    for cid, response in asyncio.run(run_all()):
        assert response.json() == {"before": cid, "after": cid}
        assert response.headers["X-Correlation-ID"] == cid
    assert correlation_id_var.get() is None
