"""Logs JSON en stdout con correlación y datos sensibles ocultos."""

import json
import logging
import re
import socket
import sys
import traceback
from contextvars import ContextVar
from datetime import datetime, timezone
from math import isfinite
from typing import Any

correlation_id_var: ContextVar[str | None] = ContextVar("correlation_id", default=None)

HOST = socket.gethostname()
SERVICE_NAME = "pokearena-api"
REDACTED = "[REDACTED]"

# Nivel mínimo cuando LOG_LEVEL no está definido, según el ambiente.
LEVEL_BY_ENVIRONMENT = {
    "development": "DEBUG",
    "dev": "DEBUG",
    "production": "WARNING",
    "prod": "WARNING",
}
VALID_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
NOISY_LIBRARIES = ("sqlalchemy", "pymongo", "httpx", "urllib3")

# Si una clave del contexto contiene alguna de estas palabras, su valor se oculta
# completo. Así también se cubren variantes como "access_token" o "user_email".
SENSITIVE_KEY_PARTS = (
    "password",
    "token",
    "authorization",
    "cookie",
    "secret",
    "api_key",
    "nonce",
    "email",
    "idempotency_key",
    "credit_card_number",
    "cardholder",
    "document_number",
    "identity_document",
    "national_id",
    "passport_number",
)

# Patrones que se buscan en el texto libre (mensaje, traceback y valores del
# contexto). Cada uno va con el texto que lo reemplaza.
_SENSITIVE_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # Bloques que SQLAlchemy agrega al texto de sus errores. Pueden ocupar varias
    # líneas y terminan antes de un salto de línea, del siguiente bloque o del final.
    (
        re.compile(r"\[SQL: .*?\](?=\s*(?:\n|$|\[parameters|\(Background))", re.S),
        "[SQL: " + REDACTED + "]",
    ),
    (
        re.compile(r"\[parameters: .*?\](?=\s*(?:\n|$|\(Background))", re.S),
        "[parameters: " + REDACTED + "]",
    ),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+"), "Bearer " + REDACTED),
    # Un JWT es header.payload.firma en base64url; el header siempre empieza con eyJ.
    (re.compile(r"\beyJ[A-Za-z0-9_-]*\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*"), REDACTED),
    # Credenciales en URLs: mysql+pymysql://u:p@, mongodb+srv://u:p@, redis://:p@.
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@]*@"), r"\1" + REDACTED + "@"),
    # Correos electrónicos: son datos personales y nunca deben quedar en un log.
    (
        re.compile(r"[A-Z0-9._%+-]+@[A-Z0-9-]+(?:\.[A-Z0-9-]+)+", re.I),
        REDACTED,
    ),
]


def hide_sensitive_text(text: str) -> str:
    """Oculta tokens, JWT, credenciales, correos y bloques SQL de SQLAlchemy."""
    for pattern, replacement in _SENSITIVE_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _is_sensitive_key(key: str) -> bool:
    """Indica si el nombre de una clave sugiere un dato sensible."""
    lowered = key.lower().replace("-", "_")
    return any(part in lowered for part in SENSITIVE_KEY_PARTS)


def hide_sensitive_value(value: Any) -> Any:
    """Oculta los datos sensibles de un valor de contexto, incluidos los
    diccionarios y las listas anidados."""
    if isinstance(value, str):
        return hide_sensitive_text(value)
    if isinstance(value, dict):
        return {
            hide_sensitive_text(key): (
                REDACTED if _is_sensitive_key(key) else hide_sensitive_value(item)
            )
            for key, item in ((str(key), item) for key, item in value.items())
        }
    if isinstance(value, (list, tuple, set)):
        return [hide_sensitive_value(item) for item in value]
    if isinstance(value, float):
        return value if isfinite(value) else None
    if value is None or isinstance(value, (bool, int)):
        return value
    # Cualquier otro objeto se convierte a texto y se revisa como tal.
    return hide_sensitive_text(str(value))


def error_context(error: BaseException) -> dict[str, str]:
    """Tipos del error y su causa para registrar fallos esperados."""
    context = {"error_type": type(error).__name__}
    if error.__cause__ is not None:
        context["cause_type"] = type(error.__cause__).__name__
    return context


class JsonFormatter(logging.Formatter):
    """Escribe cada registro como una línea JSON con los siete campos fijos."""

    def __init__(self, environment: str = "development") -> None:
        super().__init__()
        self.environment = environment.strip().lower()

    def format(self, record: logging.LogRecord) -> str:
        timestamp = datetime.fromtimestamp(record.created, tz=timezone.utc)
        entry = {
            "timestamp": timestamp.isoformat(timespec="milliseconds").replace(
                "+00:00", "Z"
            ),
            "level": record.levelname,
            "logger": record.name,
            "correlation_id": correlation_id_var.get(),
            "message": hide_sensitive_text(record.getMessage()),
            "exception": self._exception(record),
            "context": self._context(record),
        }
        return json.dumps(entry, ensure_ascii=False)

    @staticmethod
    def _exception(record: logging.LogRecord) -> dict[str, Any] | None:
        """Tipo y traceback de la excepción en ERROR o CRITICAL."""
        if (
            record.levelno < logging.ERROR
            or not record.exc_info
            or record.exc_info[0] is None
        ):
            return None
        exc_type, exc_value, exc_traceback = record.exc_info
        return {
            "type": exc_type.__name__,
            "stack_trace": [
                hide_sensitive_text(line)
                for line in traceback.format_exception(
                    exc_type, exc_value, exc_traceback
                )
            ],
        }

    def _context(self, record: logging.LogRecord) -> dict[str, Any]:
        """Contexto depurado con la identificación de la instancia."""
        raw = getattr(record, "context", None)
        context = hide_sensitive_value(raw) if isinstance(raw, dict) else {}
        context["host"] = HOST
        context["service"] = SERVICE_NAME
        context["environment"] = self.environment
        return context


def resolve_level(level: str | None, environment: str) -> tuple[str, str | None]:
    """Devuelve el nivel efectivo y, si LOG_LEVEL no era válido, un aviso."""
    default = LEVEL_BY_ENVIRONMENT.get(environment.strip().lower(), "INFO")
    if level is None or not level.strip():
        return default, None
    normalized = level.strip().upper()
    if normalized in VALID_LEVELS:
        return normalized, None
    return default, f"LOG_LEVEL inválido ({level!r}); se usa {default}."


def configure_logging(
    level: str | None = None, *, environment: str = "development"
) -> None:
    """Configura stdout y conserva los handlers instalados por otras herramientas."""
    resolved_level, level_warning = resolve_level(level, environment)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter(environment))
    handler.setLevel(resolved_level)
    handler._pokearena_handler = True  # type: ignore[attr-defined]

    root = logging.getLogger()
    for previous in root.handlers[:]:
        if getattr(previous, "_pokearena_handler", False):
            root.removeHandler(previous)
            previous.close()
    root.addHandler(handler)
    root.setLevel(resolved_level)

    for name in NOISY_LIBRARIES:
        logging.getLogger(name).setLevel(logging.WARNING)
    # uvicorn trae sus propios handlers en texto plano: se quitan para que sus
    # mensajes lleguen al logger raíz y salgan en JSON como los demás.
    for name in ("uvicorn", "uvicorn.error"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers = []
        uvicorn_logger.propagate = True
    # El middleware ya registra el acceso con el identificador de correlación.
    access = logging.getLogger("uvicorn.access")
    access.handlers = []
    access.propagate = False
    access.disabled = True

    if level_warning:
        logging.getLogger(__name__).warning(
            level_warning, extra={"context": {"event": "logging_config_warning"}}
        )
