"""Entrega la contraseña de MySQL al contenedor de la base de datos.

Docker Compose ejecuta este módulo antes de arrancar MySQL:

    python -m app.config.export_mysql_secret /run/db-secrets

Escribe la contraseña en un volumen de Docker que solo montan este paso y MySQL,
que la lee con MYSQL_PASSWORD_FILE. Así no queda en el repositorio ni en el .env,
y se vuelve a escribir desde el vault en cada arranque. La toma de Key Vault si KEY_VAULT_URL tiene valor; si no, de
MYSQL_PASSWORD.
"""

import os
import sys
from collections.abc import Mapping
from pathlib import Path

from app.config import key_vault

PASSWORD_FILE = "mysql_password"


def mysql_password(environ: Mapping[str, str]) -> str:
    """Contraseña del usuario de MySQL, desde el vault o el entorno."""
    vault_url = environ.get("KEY_VAULT_URL", "").strip()
    if vault_url:
        return key_vault.reader_factory(vault_url).get(key_vault.MYSQL_PASSWORD_SECRET)
    password = environ.get("MYSQL_PASSWORD", "")
    if not password:
        raise key_vault.KeyVaultUnavailableError(
            "Define KEY_VAULT_URL (y la service principal) o MYSQL_PASSWORD."
        )
    return password


def export(directory: Path, environ: Mapping[str, str]) -> Path:
    """Escribe la contraseña en directory y devuelve la ruta del archivo."""
    target = directory / PASSWORD_FILE
    target.write_text(mysql_password(environ), encoding="utf-8")
    # MySQL la lee con su propio usuario, distinto del que escribe.
    target.chmod(0o644)
    return target


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(
            "Uso: python -m app.config.export_mysql_secret <carpeta>", file=sys.stderr
        )
        return 2
    try:
        path = export(Path(argv[1]), os.environ)
    except key_vault.KeyVaultUnavailableError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    source = "Key Vault" if os.environ.get("KEY_VAULT_URL", "").strip() else "entorno"
    print(f"Contraseña de MySQL entregada desde {source} en {path.parent}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
