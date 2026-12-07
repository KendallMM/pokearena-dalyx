# Levanta PokéArena con los secretos de Azure Key Vault (Windows / PowerShell).
#
# Pide con tu sesión de `az login` un token de acceso al vault (vence en ~1 hora)
# y se lo pasa a docker compose. La app lo usa solo al arrancar para leer
# mysql-password y jwt-secret. En el .env no queda ninguna credencial.
#
# Uso: .\scripts\dev-up.ps1 [argumentos de docker compose up]
#   .\scripts\dev-up.ps1 --build
#   .\scripts\dev-up.ps1 -d --build backend
$ErrorActionPreference = "Stop"
Set-Location (Join-Path $PSScriptRoot "..")

$vaultUrl = ""
if (Test-Path ".env") {
    $line = Get-Content ".env" | Where-Object { $_ -match '^KEY_VAULT_URL=' } | Select-Object -Last 1
    if ($line) { $vaultUrl = ($line -replace '^KEY_VAULT_URL=', '').Trim() }
}
if (-not $vaultUrl) {
    Write-Host "KEY_VAULT_URL está vacío en .env: se usan MYSQL_PASSWORD y JWT_SECRET del .env."
    docker compose up @args
    exit $LASTEXITCODE
}

if (-not (Get-Command az -ErrorAction SilentlyContinue)) {
    Write-Error "Instala la CLI de Azure (az) y ejecuta 'az login'."
}

$info = az account get-access-token --resource https://vault.azure.net `
    --query "{token:accessToken, expires:expires_on}" --output json 2>$null
if ($LASTEXITCODE -ne 0 -or -not $info) {
    Write-Error "No se pudo obtener el acceso a Key Vault. Ejecuta 'az login' y reintenta."
}
$token = $info | ConvertFrom-Json
$env:KEY_VAULT_ACCESS_TOKEN = $token.token
$env:KEY_VAULT_ACCESS_TOKEN_EXPIRES_ON = "$($token.expires)"

Write-Host "Acceso a Key Vault obtenido con tu cuenta ($vaultUrl). Vence en ~1 hora;"
Write-Host "si reinicias la app después, vuelve a ejecutar este script."
docker compose up @args
exit $LASTEXITCODE
