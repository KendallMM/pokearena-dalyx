"""Contrato de error único: toda respuesta de error tiene la misma forma y sale por
el mismo mecanismo (gateway/errors.py), sin importar el origen del error."""

import json
import re

import pytest
from fastapi import Depends
from sqlalchemy.exc import OperationalError
from starlette.middleware import Middleware
from starlette.types import ASGIApp, Receive, Scope, Send

from app.api.gateway.errors import GENERIC_VALIDATION_REASON, validation_reason
from app.business.shared.errors import (
    ConflictError,
    IdentityProviderUnavailableError,
    NotFoundError,
    RateLimitError,
    ServiceUnavailableError,
    ValidationFailedError,
)

ERROR_FIELDS = {"code", "message", "field", "correlation_id"}
# Lo que nunca debe llegar al cliente en el message.
LEAKS = re.compile(
    r"Traceback|File \"|SELECT|INSERT|sqlalchemy|pymysql|Input should|"
    r"datos sensibles|localhost|mysql://|\\\\|/app/",
    re.IGNORECASE,
)


def _db_down() -> ServiceUnavailableError:
    error = ServiceUnavailableError("La base de datos no responde. Reintenta.")
    error.__cause__ = OperationalError(
        "SELECT * FROM players WHERE email = %s", ("ash@example.com",), Exception()
    )
    return error


class _RaisingMiddleware:
    """Middleware ASGI que lanza un error en las rutas /test/mw-…"""

    def __init__(self, app: ASGIApp, error: Exception, prefix: str) -> None:
        self.app = app
        self.error = error
        self.prefix = prefix

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"].startswith(self.prefix):
            raise self.error
        await self.app(scope, receive, send)


def _route_raising(app, path: str, error: Exception) -> None:
    @app.get(path)
    def handler() -> None:
        raise error


def _dependency_raising(app, path: str, error: Exception) -> None:
    def dependency() -> None:
        raise error

    @app.get(path)
    def handler(_: None = Depends(dependency)) -> None:
        return None


def _inner_middleware(app, error: Exception) -> None:
    # Dentro del middleware de correlación (después de él en la cadena).
    app.user_middleware.append(
        Middleware(_RaisingMiddleware, error=error, prefix="/test/mw-inner")
    )


def _outer_middleware(app, error: Exception) -> None:
    # Por fuera del middleware de correlación: add_middleware lo pone primero.
    app.add_middleware(_RaisingMiddleware, error=error, prefix="/test/mw-outer")


def _admin_post(client, make_token, body, role="content_admin"):
    headers = {
        "Authorization": f"Bearer {make_token(role=role)}",
        "Idempotency-Key": "k",
        "Content-Type": "application/json",
    }
    return client.post("/test/things", content=body, headers=headers)


# (id, preparar la app, hacer la solicitud, status, code esperado)
CASES = [
    (
        "dominio-400",
        lambda app: _route_raising(
            app, "/test/e400", ValidationFailedError("El costo no es válido.", "cost")
        ),
        lambda c, t: c.get("/test/e400"),
        400,
        "validation_failed",
    ),
    (
        "dominio-401",
        lambda app: None,
        lambda c, t: c.post("/test/things", json={"name": "a", "cost": 1}),
        401,
        "not_authenticated",
    ),
    (
        "dominio-403",
        lambda app: None,
        lambda c, t: _admin_post(c, t, '{"name": "a", "cost": 1}', role="player"),
        403,
        "permission_denied",
    ),
    (
        "dominio-404",
        lambda app: _route_raising(app, "/test/e404", NotFoundError("No existe.")),
        lambda c, t: c.get("/test/e404"),
        404,
        "not_found",
    ),
    (
        "dominio-409",
        lambda app: _route_raising(app, "/test/e409", ConflictError("Ya existe.")),
        lambda c, t: c.get("/test/e409"),
        409,
        "conflict",
    ),
    (
        "dominio-429",
        lambda app: _route_raising(
            app, "/test/e429", RateLimitError("Espera.", retry_after_seconds=30)
        ),
        lambda c, t: c.get("/test/e429"),
        429,
        "rate_limit_exceeded",
    ),
    (
        "dominio-503",
        lambda app: _route_raising(app, "/test/e503", _db_down()),
        lambda c, t: c.get("/test/e503"),
        503,
        "service_unavailable",
    ),
    (
        "dominio-503-google",
        lambda app: _route_raising(
            app,
            "/test/e503g",
            IdentityProviderUnavailableError("Google no responde. Reintenta."),
        ),
        lambda c, t: c.get("/test/e503g"),
        503,
        "identity_provider_unavailable",
    ),
    (
        "validacion-campo",
        lambda app: None,
        lambda c, t: _admin_post(c, t, '{"name": "a", "cost": 99}'),
        400,
        "validation_failed",
    ),
    (
        "validacion-json-roto",
        lambda app: None,
        lambda c, t: _admin_post(c, t, '{"name": '),
        400,
        "validation_failed",
    ),
    (
        "ruta-inexistente",
        lambda app: None,
        lambda c, t: c.get("/no/existe"),
        404,
        "not_found",
    ),
    (
        "metodo-no-permitido",
        lambda app: None,
        lambda c, t: c.delete("/health"),
        405,
        "method_not_allowed",
    ),
    (
        "inesperado-500",
        lambda app: None,
        lambda c, t: c.get("/test/boom"),
        500,
        "internal_error",
    ),
    (
        "dependencia-dominio",
        lambda app: _dependency_raising(app, "/test/dep409", ConflictError("Ocupado.")),
        lambda c, t: c.get("/test/dep409"),
        409,
        "conflict",
    ),
    (
        "dependencia-inesperada",
        lambda app: _dependency_raising(
            app, "/test/dep500", RuntimeError("datos sensibles en la dependencia")
        ),
        lambda c, t: c.get("/test/dep500"),
        500,
        "internal_error",
    ),
    (
        "middleware-interno-dominio",
        lambda app: _inner_middleware(
            app, RateLimitError("Espera.", retry_after_seconds=5)
        ),
        lambda c, t: c.get("/test/mw-inner"),
        429,
        "rate_limit_exceeded",
    ),
    (
        "middleware-interno-inesperado",
        lambda app: _inner_middleware(app, RuntimeError("datos sensibles")),
        lambda c, t: c.get("/test/mw-inner"),
        500,
        "internal_error",
    ),
    (
        "middleware-externo-dominio",
        lambda app: _outer_middleware(app, _db_down()),
        lambda c, t: c.get("/test/mw-outer"),
        503,
        "service_unavailable",
    ),
    (
        "middleware-externo-inesperado",
        lambda app: _outer_middleware(app, RuntimeError("datos sensibles")),
        lambda c, t: c.get("/test/mw-outer"),
        500,
        "internal_error",
    ),
]


@pytest.mark.parametrize(
    "prepare, call, status, code",
    [case[1:] for case in CASES],
    ids=[case[0] for case in CASES],
)
def test_every_error_has_the_same_contract(
    client, make_token, prepare, call, status, code
) -> None:
    prepare(client.app)
    response = call(client, make_token)

    assert response.status_code == status
    assert response.headers["content-type"] == "application/json"
    body = response.json()
    assert set(body) == ERROR_FIELDS
    assert "detail" not in response.text
    assert isinstance(body["code"], str) and body["code"] == code
    assert isinstance(body["message"], str) and body["message"]
    assert body["field"] is None or isinstance(body["field"], str)
    assert isinstance(body["correlation_id"], str) and body["correlation_id"]
    assert body["correlation_id"] == response.headers["X-Correlation-ID"]
    assert not LEAKS.search(body["message"]), body["message"]
    if status == 401:
        assert response.headers["WWW-Authenticate"] == "Bearer"
    if status == 429:
        assert int(response.headers["Retry-After"]) > 0


def test_sent_correlation_id_is_kept_in_body_and_header_for_every_origin(
    client,
) -> None:
    _dependency_raising(client.app, "/test/dep", ConflictError("Ocupado."))
    for path in ("/test/boom", "/test/dep", "/no/existe"):
        response = client.get(path, headers={"X-Correlation-ID": "ref-123"})
        assert response.json()["correlation_id"] == "ref-123"
        assert response.headers["X-Correlation-ID"] == "ref-123"


def test_validation_messages_are_spanish_and_name_the_field(client, make_token) -> None:
    cases = {
        '{"name": "", "cost": 1}': ("name", "al menos 1 caracteres"),
        '{"name": "a", "cost": "abc"}': ("cost", "número entero"),
        '{"name": "a", "cost": 99}': ("cost", "menor o igual que 10"),
        '{"cost": 1}': ("name", "es obligatorio"),
        '{"name": "a", "cost": 1': (None, "no es un JSON válido"),
    }
    for raw, (field, text) in cases.items():
        body = _admin_post(client, make_token, raw).json()
        assert body["field"] == field, raw
        assert text in body["message"], body["message"]


def test_unknown_validation_type_uses_a_generic_reason_not_pydantic_text() -> None:
    assert validation_reason("tipo_nuevo_de_pydantic", {}) == GENERIC_VALIDATION_REASON
    assert validation_reason("greater_than_equal", {}) == GENERIC_VALIDATION_REASON
    assert validation_reason("greater_than_equal", {"ge": 0}) == (
        "debe ser mayor o igual que 0."
    )


def test_openapi_documents_error_response_on_every_error_of_every_route(
    client,
) -> None:
    schema = client.get("/openapi.json").json()
    assert '"422"' not in json.dumps(schema)
    assert "HTTPValidationError" not in schema["components"]["schemas"]
    error_schema = {"$ref": "#/components/schemas/ErrorResponse"}
    for path, operations in schema["paths"].items():
        for method, operation in operations.items():
            responses = operation["responses"]
            assert "500" in responses, (method, path)
            if path != "/health" and not path.startswith("/test/"):
                assert "503" in responses, (method, path)
            for status, response in responses.items():
                if status[0] in "45":
                    content = response["content"]["application/json"]["schema"]
                    assert content == error_schema, (method, path, status)
    assert "503" not in schema["paths"]["/health"]["get"]["responses"]
