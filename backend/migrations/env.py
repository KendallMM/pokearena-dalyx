"""Configuración de Alembic. La URL sale de la configuración del ambiente."""

import logging

from alembic import context
from alembic.util import CommandError
from sqlalchemy import create_engine

from app.config.settings import get_settings
from app.observability.logging import configure_logging
from app.persistence.relational.models import Base

config = context.config
target_metadata = Base.metadata
logger = logging.getLogger("app.migrations")


def _configure_cli_logging() -> None:
    """Desde la línea de comandos (al arrancar el contenedor), los logs de las
    migraciones salen en el mismo JSON que la API. Las pruebas llaman a Alembic
    desde Python y conservan su propia configuración."""
    if config.cmd_opts is None:
        return
    settings = get_settings()
    configure_logging(settings.log_level, environment=settings.environment)


_configure_cli_logging()


def _url() -> str:
    return config.get_main_option("sqlalchemy.url") or get_settings().mysql_url


def run_migrations_offline() -> None:
    context.configure(url=_url(), target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(_url())
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


try:
    if context.is_offline_mode():
        run_migrations_offline()
    else:
        run_migrations_online()
except CommandError:
    raise  # Alembic ya la registra (logger alembic.util.messaging) en el mismo formato.
except Exception:
    # Un solo registro con traceback; la excepción sigue para que el arranque se
    # detenga como antes. El formateador de logs oculta credenciales y SQL.
    logger.exception(
        "Falló la migración de la base de datos",
        extra={"context": {"event": "migration_failed"}},
    )
    raise
