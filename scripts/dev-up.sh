#!/usr/bin/env bash
# Levanta PokéArena con los secretos de Azure Key Vault.
#
# Pide con tu sesión de `az login` un token de acceso al vault (vence en ~1 hora)
# y se lo pasa a docker compose. La app lo usa solo al arrancar para leer
# mysql-password y jwt-secret. En el .env no queda ninguna credencial.
#
# Uso: ./scripts/dev-up.sh [argumentos de docker compose up]
#   ./scripts/dev-up.sh --build
#   ./scripts/dev-up.sh -d --build backend
set -euo pipefail
cd "$(dirname "$0")/.."

vault_url="$(sed -n 's/^KEY_VAULT_URL=//p' .env 2>/dev/null | tail -n 1 | tr -d '[:space:]')"
if [ -z "$vault_url" ]; then
  echo "KEY_VAULT_URL está vacío en .env: se usan MYSQL_PASSWORD y JWT_SECRET del .env."
  exec docker compose up "$@"
fi

if ! command -v az >/dev/null 2>&1; then
  echo "Error: instala la CLI de Azure (az) y ejecuta 'az login'." >&2
  exit 1
fi

if ! token_info="$(az account get-access-token --resource https://vault.azure.net \
    --query "[accessToken, expires_on]" --output tsv 2>/dev/null)"; then
  echo "Error: no se pudo obtener el acceso a Key Vault. Ejecuta 'az login' y reintenta." >&2
  exit 1
fi

KEY_VAULT_ACCESS_TOKEN="$(printf '%s\n' "$token_info" | sed -n 1p)"
KEY_VAULT_ACCESS_TOKEN_EXPIRES_ON="$(printf '%s\n' "$token_info" | sed -n 2p)"
export KEY_VAULT_ACCESS_TOKEN KEY_VAULT_ACCESS_TOKEN_EXPIRES_ON

echo "Acceso a Key Vault obtenido con tu cuenta ($vault_url). Vence en ~1 hora;"
echo "si reinicias la app después, vuelve a ejecutar este script."
exec docker compose up "$@"
