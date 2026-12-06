"""Migraciones: suben, bajan y dejan los datos iniciales."""

import json
import os
import subprocess
import sys

from alembic import command
from sqlalchemy import create_engine, inspect

from tests.integration.conftest import BACKEND_DIR, alembic_config


def test_upgrade_creates_tables_and_downgrade_removes_them(database_url) -> None:
    config = alembic_config(database_url)
    command.upgrade(config, "head")
    tables = set(inspect(create_engine(database_url)).get_table_names())
    assert {"card_types", "rarities", "abilities"} <= tables

    command.downgrade(config, "base")
    tables = set(inspect(create_engine(database_url)).get_table_names())
    assert not {"card_types", "rarities", "abilities"} & tables


def test_location_catalog_is_seeded_and_locations_table_enforces_ranges(
    database_url,
) -> None:
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError

    command.upgrade(alembic_config(database_url), "head")
    engine = create_engine(database_url)
    with engine.begin() as connection:
        codes = connection.execute(
            text("SELECT code FROM location_effect_types ORDER BY id")
        ).scalars()
        assert list(codes) == ["type_bonus", "cost_modifier", "turn_restriction"]

    insert = text(
        "INSERT INTO locations (name, description, card_limit, extra_energy_mode, "
        "extra_energy_amount, effect_parameters, image_id, status) VALUES "
        "('a', 'b', :limit, :mode, :amount, '{}', 'x', 'pending_thumbnail')"
    )
    valid = {"limit": 5, "mode": "per_card", "amount": 2}
    with engine.begin() as connection:
        connection.execute(insert, valid)
    for bad in [
        {**valid, "limit": 6},
        {**valid, "limit": -1},
        {**valid, "amount": 3},  # el máximo por carta es 2
        {"limit": 1, "mode": "fixed", "amount": 4},  # el máximo fijo es 3
        {**valid, "mode": "weekly"},
    ]:
        try:
            with engine.begin() as connection:
                connection.execute(insert, bad)
        except IntegrityError:
            continue
        raise AssertionError(f"La base aceptó un valor inválido: {bad}")


def test_search_name_is_added_and_backfilled_for_existing_cards(database_url) -> None:
    from sqlalchemy import text

    config = alembic_config(database_url)
    command.upgrade(config, "0004")
    engine = create_engine(database_url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO cards (code, name, cost, power, card_type_id, rarity_id, "
                "ability_id, image_id, status) VALUES ('PKA-PSI-001', 'Psíquico  Ñandú', "
                "1, 1, 5, 1, 1, 'x', 'available')"
            )
        )

    command.upgrade(config, "head")
    with engine.begin() as connection:
        assert (
            connection.execute(text("SELECT search_name FROM cards")).scalar()
            == "psiquico nandu"
        )

    command.downgrade(config, "0004")
    columns = {
        c["name"] for c in inspect(create_engine(database_url)).get_columns("cards")
    }
    assert "search_name" not in columns


def test_cube_history_backfills_previous_initial_deliveries(database_url) -> None:
    """Los cubos iniciales entregados antes del historial quedan registrados."""
    from sqlalchemy import text

    config = alembic_config(database_url)
    command.upgrade(config, "0006")
    engine = create_engine(database_url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO players (id, name, email, cubes) VALUES "
                "('p1', 'A', 'a@x', 100), ('p2', 'B', 'b@x', 0)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO initial_collection_deliveries "
                "(player_id, status, cubes_granted, delivered_at) VALUES "
                "('p1', 'delivered', 100, '2026-11-01 12:00:00'), "
                "('p2', 'pending', NULL, NULL)"
            )
        )
    command.upgrade(config, "head")
    with engine.begin() as connection:
        rows = connection.execute(
            text("SELECT player_id, amount, balance_after, reason FROM cube_movements")
        ).all()
    assert [tuple(row) for row in rows] == [("p1", 100, 100, "initial_collection")]
    command.downgrade(config, "0006")
    assert (
        "cube_movements" not in inspect(create_engine(database_url)).get_table_names()
    )


# --- Logs de las migraciones al arrancar el contenedor -----------------------------

LOG_FIELDS = {
    "timestamp",
    "level",
    "logger",
    "correlation_id",
    "message",
    "exception",
    "context",
}


def _run_alembic(tmp_path, database_url, *args):
    """Ejecuta Alembic como lo hace el contenedor (CLI) y lee sus logs de la salida
    estándar."""
    env = {
        **os.environ,
        "MYSQL_URL": database_url,
        "MONGO_URL": "mongodb://no-se-usa:27017",
        "REDIS_URL": "redis://no-se-usa:6379/0",
        "JWT_SECRET": "x" * 32,
        "ENVIRONMENT": "development",
        "LOG_LEVEL": "",
    }
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "-c",
            str(BACKEND_DIR / "alembic.ini"),
            *args,
        ],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    # Toda la salida es JSON, salvo la línea "FAILED: ..." que la propia línea de
    # comandos de Alembic imprime cuando una migración falla.
    output = [line for line in result.stdout.splitlines() if line.strip()]
    plain = [line for line in output if not line.startswith("{")]
    assert all(line.startswith("FAILED: ") for line in plain), plain
    lines = [json.loads(line) for line in output if line.startswith("{")]
    return result, lines


def test_cli_migrations_write_json_logs_with_timestamp_to_stdout(
    tmp_path, database_url
) -> None:
    result, lines = _run_alembic(tmp_path, database_url, "upgrade", "head")
    assert result.returncode == 0, result.stderr
    assert lines, "Las migraciones no escribieron logs"
    assert all(set(entry) == LOG_FIELDS for entry in lines)
    assert all(entry["timestamp"].endswith("Z") for entry in lines)
    assert any(entry["logger"].startswith("alembic") for entry in lines)


def test_unknown_revision_is_logged_once_by_alembic(tmp_path, database_url) -> None:
    result, lines = _run_alembic(tmp_path, database_url, "upgrade", "no-existe")
    assert result.returncode != 0
    (error,) = [entry for entry in lines if entry["level"] == "ERROR"]
    assert error["logger"] == "alembic.util.messaging"
    assert error["timestamp"].endswith("Z")


def test_unreachable_database_logs_migration_failed_once(tmp_path) -> None:
    missing = tmp_path / "no-existe" / "db.sqlite"
    result, lines = _run_alembic(tmp_path, f"sqlite:///{missing}", "upgrade", "head")
    assert result.returncode != 0
    (error,) = [entry for entry in lines if entry["level"] == "ERROR"]
    assert error["logger"] == "app.migrations"
    assert error["context"]["event"] == "migration_failed"
    assert error["exception"]["type"] == "OperationalError"
    assert error["timestamp"].endswith("Z")
