"""Logs JSON: formato, niveles, salida por consola y datos sensibles ocultos."""

import json
import logging
import sys
from datetime import datetime

import pytest
from sqlalchemy.exc import IntegrityError

from app.observability.logging import (
    HOST,
    REDACTED,
    JsonFormatter,
    configure_logging,
    correlation_id_var,
    resolve_level,
    hide_sensitive_text,
    hide_sensitive_value,
)

FIELDS = [
    "timestamp",
    "level",
    "logger",
    "correlation_id",
    "message",
    "exception",
    "context",
]
JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
    ".eyJzdWIiOiIxMjM0NTY3ODkwIn0"
    ".SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
)
WATCHED_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")


@pytest.fixture(autouse=True)
def restore_logging():
    """Cada prueba deja el logging como lo encontró."""
    root = logging.getLogger()
    saved_handlers, saved_level = list(root.handlers), root.level
    saved = {
        name: (
            list(logging.getLogger(name).handlers),
            logging.getLogger(name).propagate,
            logging.getLogger(name).disabled,
            logging.getLogger(name).level,
        )
        for name in WATCHED_LOGGERS + ("sqlalchemy",)
    }
    yield
    for handler in root.handlers:
        if handler not in saved_handlers:
            handler.close()
    root.handlers = saved_handlers
    root.setLevel(saved_level)
    for name, (handlers, propagate, disabled, level) in saved.items():
        target = logging.getLogger(name)
        target.handlers, target.propagate = handlers, propagate
        target.disabled = disabled
        target.setLevel(level)


def _own_handlers() -> list[logging.Handler]:
    return [
        h
        for h in logging.getLogger().handlers
        if getattr(h, "_pokearena_handler", False)
    ]


def _lines(text: str) -> list[dict]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _format(record: logging.LogRecord) -> dict:
    return json.loads(JsonFormatter().format(record))


def _record(level=logging.INFO, msg="mensaje", context=None, exc_info=None):
    record = logging.LogRecord("app.prueba", level, __file__, 1, msg, (), exc_info)
    if context is not None:
        record.context = context
    return record


# --- Formato -----------------------------------------------------------------


def _assert_contract(entry: dict) -> None:
    assert list(entry) == FIELDS
    datetime.fromisoformat(entry["timestamp"])
    assert isinstance(entry["level"], str)
    assert isinstance(entry["logger"], str)
    assert entry["correlation_id"] is None or isinstance(entry["correlation_id"], str)
    assert isinstance(entry["message"], str)
    assert entry["exception"] is None or isinstance(entry["exception"], dict)
    assert isinstance(entry["context"], dict)
    assert entry["context"]["host"] == HOST
    assert entry["context"]["service"] == "pokearena-api"


def test_every_level_and_logger_writes_the_same_seven_fields(capsys) -> None:
    configure_logging("DEBUG")
    names = ("app.business.algo", "app.api.gateway.errors", "uvicorn.error", "otro")
    levels = ("debug", "info", "warning", "error", "critical")
    for name in names:
        for level in levels:
            getattr(logging.getLogger(name), level)("hola %s", name)
    entries = _lines(capsys.readouterr().out)
    assert len(entries) == len(names) * len(levels)
    for entry in entries:
        _assert_contract(entry)
    assert {e["level"] for e in entries} == {lvl.upper() for lvl in levels}
    assert {e["logger"] for e in entries} == set(names)


def test_timestamp_comes_from_the_record_creation_time() -> None:
    record = _record()
    record.created = 0.0
    assert _format(record)["timestamp"] == "1970-01-01T00:00:00.000Z"


def test_exception_is_null_without_an_exception() -> None:
    assert _format(_record())["exception"] is None


def test_production_warning_includes_environment_without_traceback(capsys) -> None:
    configure_logging(environment="production")
    logger = logging.getLogger("app.prueba")
    logger.debug("Detalle de desarrollo")
    try:
        raise ValueError("fallo recuperable")
    except ValueError:
        logger.warning("Se reintentará la operación", exc_info=True)
    (entry,) = _lines(capsys.readouterr().out)
    assert entry["context"]["environment"] == "production"
    assert entry["exception"] is None


def test_logger_exception_writes_the_real_stack_trace(capsys) -> None:
    configure_logging("DEBUG")

    def explota() -> None:
        raise ValueError("algo salió mal")

    try:
        explota()
    except ValueError:
        logging.getLogger("app.prueba").exception("Falló")
    (entry,) = _lines(capsys.readouterr().out)
    _assert_contract(entry)
    assert entry["exception"]["type"] == "ValueError"
    trace = "".join(entry["exception"]["stack_trace"])
    assert trace.startswith("Traceback (most recent call last):")
    assert "in explota" in trace
    assert "ValueError: algo salió mal" in trace


def test_context_always_includes_instance_metadata() -> None:
    instance = {"host": HOST, "service": "pokearena-api", "environment": "development"}
    assert _format(_record())["context"] == instance
    no_dict = _record(context="no es un diccionario")
    assert _format(no_dict)["context"] == instance
    entry = _format(_record(context={"deck_id": 7}))
    assert entry["context"] == {"deck_id": 7, **instance}


def test_correlation_id_comes_from_the_current_context() -> None:
    token = correlation_id_var.set("abc-123")
    try:
        assert _format(_record())["correlation_id"] == "abc-123"
    finally:
        correlation_id_var.reset(token)
    assert _format(_record())["correlation_id"] is None


# --- Niveles -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("environment", "expected"),
    [
        ("development", "DEBUG"),
        ("qa", "INFO"),
        ("production", "WARNING"),
        ("desconocido", "INFO"),
    ],
)
def test_level_defaults_by_environment(environment, expected) -> None:
    assert resolve_level(None, environment) == (expected, None)
    assert resolve_level("  ", environment) == (expected, None)


def test_log_level_overrides_the_environment() -> None:
    assert resolve_level("error", "development") == ("ERROR", None)
    assert resolve_level("debug", "production") == ("DEBUG", None)


def test_invalid_log_level_falls_back_and_warns(capsys) -> None:
    level, warning = resolve_level("RUIDOSO", "production")
    assert level == "WARNING" and "RUIDOSO" in warning
    configure_logging("RUIDOSO", environment="production")
    (entry,) = _lines(capsys.readouterr().out)
    assert entry["level"] == "WARNING"
    assert entry["context"]["event"] == "logging_config_warning"


def test_minimum_level_filters_lower_records(capsys) -> None:
    configure_logging("WARNING")
    log = logging.getLogger("app.prueba")
    log.info("no aparece")
    log.warning("aparece")
    assert [e["message"] for e in _lines(capsys.readouterr().out)] == ["aparece"]


def test_minimum_level_follows_the_environment(capsys) -> None:
    configure_logging(None, environment="production")
    log = logging.getLogger("app.prueba")
    log.info("no aparece")
    log.error("aparece")
    assert [e["message"] for e in _lines(capsys.readouterr().out)] == ["aparece"]


def test_noisy_libraries_and_uvicorn_are_configured() -> None:
    configure_logging("DEBUG")
    assert logging.getLogger("sqlalchemy").level == logging.WARNING
    for name in ("uvicorn", "uvicorn.error"):
        assert logging.getLogger(name).handlers == []
        assert logging.getLogger(name).propagate is True
    access = logging.getLogger("uvicorn.access")
    assert access.disabled and access.propagate is False


# --- Salida ------------------------------------------------------------------


def test_console_output_writes_json_lines_to_stdout(capsys) -> None:
    configure_logging("INFO")
    logging.getLogger("app.prueba").info("por consola")
    (entry,) = _lines(capsys.readouterr().out)
    assert entry["message"] == "por consola"


def test_reconfiguring_does_not_duplicate_handlers(capsys) -> None:
    foreign = logging.NullHandler()
    logging.getLogger().addHandler(foreign)
    configure_logging("INFO")
    configure_logging("DEBUG")
    configure_logging("WARNING")
    configure_logging("INFO")
    assert len(_own_handlers()) == 1
    assert foreign in logging.getLogger().handlers  # los ajenos se conservan
    logging.getLogger("app.prueba").info("una sola vez")
    assert len(_lines(capsys.readouterr().out)) == 1


# --- Datos sensibles ------------------------------------------------------------


def test_bearer_tokens_are_redacted() -> None:
    text = hide_sensitive_text("Authorization: Bearer abc.def-123_xyz")
    assert "abc.def-123_xyz" not in text
    assert "Bearer " + REDACTED in text


def test_jwt_are_redacted_even_without_bearer() -> None:
    text = hide_sensitive_text(f"token recibido {JWT} al validar")
    assert JWT not in text and REDACTED in text


@pytest.mark.parametrize(
    "url",
    [
        "mysql+pymysql://pokearena:s3creta@mysql:3306/pokearena",
        "mongodb+srv://usuario:clave@cluster.example.net/db",
        "redis://:clave@redis:6379/0",
    ],
)
def test_credentials_in_urls_are_redacted(url) -> None:
    text = hide_sensitive_text(f"No se pudo conectar a {url}")
    assert "s3creta" not in text and "clave" not in text
    assert REDACTED + "@" in text


def test_sqlalchemy_sql_and_parameters_are_redacted(capsys) -> None:
    configure_logging("DEBUG")
    error = IntegrityError(
        "INSERT INTO users (email, display_name) VALUES (%s, %s)",
        ("ash@example.com", "Ash Ketchum"),
        Exception("Duplicate entry"),
    )
    try:
        raise error
    except IntegrityError as exc:
        logging.getLogger("app.prueba").exception("Falló: %s", exc)
    output = capsys.readouterr().out
    (entry,) = _lines(output)
    for secret in ("INSERT INTO", "ash@example.com", "Ash Ketchum"):
        assert secret not in output
    assert "[SQL: " + REDACTED + "]" in entry["message"]
    assert "[parameters: " + REDACTED + "]" in entry["message"]
    assert entry["exception"]["type"] == "IntegrityError"


def test_sensitive_context_keys_are_redacted_recursively() -> None:
    context = {
        "password": "x",
        "Authorization": "Bearer y",
        "refresh_token": "z",
        "Idempotency-Key": "op-1",
        "user_email": "ash@example.com",
        "cookie": "sid=1",
        "nonce": "n",
        "client_secret": "s",
        "credit_card_number": "número de prueba",
        "identity_document": "documento de prueba",
        "nested": [{"api_key": "k", "deck_id": 3}],
        "deck_id": 3,
    }
    clean = hide_sensitive_value(context)
    for key in (
        "password",
        "Authorization",
        "refresh_token",
        "Idempotency-Key",
        "user_email",
        "cookie",
        "nonce",
        "client_secret",
        "credit_card_number",
        "identity_document",
    ):
        assert clean[key] == REDACTED
    assert clean["nested"] == [{"api_key": REDACTED, "deck_id": 3}]
    assert clean["deck_id"] == 3


def test_formatter_hides_sensitive_data_in_message_context_and_stack_trace() -> None:
    try:
        raise RuntimeError(f"falló con Bearer {JWT}")
    except RuntimeError:
        record = _record(
            level=logging.ERROR,
            msg=f"url mysql+pymysql://u:clave@db/x token {JWT}",
            context={"token": JWT, "detalle": f"Bearer {JWT}"},
            exc_info=sys.exc_info(),
        )
    text = JsonFormatter().format(record)
    assert JWT not in text and "clave" not in text


def test_formatter_redacts_email_in_message_context_and_traceback() -> None:
    email = "Ana+alertas@Example.com"
    try:
        raise RuntimeError(f"Falló para {email}")
    except RuntimeError:
        record = _record(
            level=logging.ERROR,
            msg=f"Contacto: {email}",
            context={"details": [{"recipient": email}]},
            exc_info=sys.exc_info(),
        )
    raw = JsonFormatter().format(record)
    entry = json.loads(raw)
    assert email not in raw
    assert entry["message"] == f"Contacto: {REDACTED}"
    assert entry["context"]["details"] == [{"recipient": REDACTED}]
    assert f"RuntimeError: Falló para {REDACTED}" in "".join(
        entry["exception"]["stack_trace"]
    )


def test_context_redacts_data_in_keys_and_uses_null_for_nonfinite_numbers() -> None:
    metrics = {"person@example.com": float("nan"), "max": float("inf")}
    text = JsonFormatter().format(_record(context={"metrics": metrics}))
    assert "person@example.com" not in text
    assert json.loads(text)["context"]["metrics"] == {REDACTED: None, "max": None}
