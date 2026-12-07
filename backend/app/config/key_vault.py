"""Secretos guardados en Azure Key Vault.

Si KEY_VAULT_URL tiene valor, los secretos de la aplicación se leen del vault al
arrancar y nunca se escriben en archivos. Si está vacío, se usan las variables de
entorno, como en las pruebas o en una máquina sin acceso al vault.

Identidad con la que se abre el vault:

- En local, la cuenta de Entra ID de quien levanta la app. El script
  scripts/dev-up.sh pide con `az login` un token de acceso al vault (vence en
  aprox. 1 hora) y lo entrega en KEY_VAULT_ACCESS_TOKEN. La app solo lo usa al
  arrancar, y en el .env no queda ninguna credencial.
- Sin ese token, DefaultAzureCredential: una service principal (AZURE_TENANT_ID,
  AZURE_CLIENT_ID, AZURE_CLIENT_SECRET) o, desplegada en Azure, la identidad
  administrada del servicio, sin cambiar este código.
"""

import os
import time
from collections.abc import Callable, Mapping
from typing import Any, Protocol

from pydantic.fields import FieldInfo
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource

# Campo de Settings -> nombre del secreto en Key Vault.
SECRETS_BY_FIELD: Mapping[str, str] = {
    "jwt_secret": "jwt-secret",
    "mysql_password": "mysql-password",
}
# Secreto que necesita el contenedor de MySQL para crear su usuario.
MYSQL_PASSWORD_SECRET = "mysql-password"

# Token de acceso al vault y su vencimiento (segundos desde 1970), que entrega
# scripts/dev-up.sh.
ACCESS_TOKEN_ENV = "KEY_VAULT_ACCESS_TOKEN"
ACCESS_TOKEN_EXPIRES_ENV = "KEY_VAULT_ACCESS_TOKEN_EXPIRES_ON"
# Si no se indica el vencimiento, se asume el típico de un token de Entra ID.
DEFAULT_TOKEN_SECONDS = 3600


class KeyVaultUnavailableError(RuntimeError):
    """No se pudo leer un secreto. El mensaje nunca incluye su valor."""


class SecretReader(Protocol):
    def get(self, name: str) -> str:
        """Valor actual del secreto. Lanza KeyVaultUnavailableError si falla."""
        ...


class AccessTokenCredential:
    """Credencial de Azure a partir de un token ya emitido para el vault.

    No renueva el token: sirve para leer los secretos al arrancar la app.
    """

    def __init__(self, token: str, expires_on: int) -> None:
        self._token = token
        self._expires_on = expires_on

    def get_token(self, *scopes: str, **kwargs: Any):
        from azure.core.credentials import AccessToken

        return AccessToken(self._token, self._expires_on)


def credential_from_environment(environ: Mapping[str, str] = os.environ):
    """Token de dev-up.sh si existe; si no, DefaultAzureCredential."""
    token = environ.get(ACCESS_TOKEN_ENV, "").strip()
    if token:
        expires = environ.get(ACCESS_TOKEN_EXPIRES_ENV, "").strip()
        expires_on = (
            int(expires)
            if expires.isdigit()
            else int(time.time()) + DEFAULT_TOKEN_SECONDS
        )
        return AccessTokenCredential(token, expires_on)
    from azure.identity import DefaultAzureCredential

    # Un contenedor no tiene navegador: nunca abrir un inicio de sesión.
    return DefaultAzureCredential(exclude_interactive_browser_credential=True)


class AzureKeyVaultReader:
    """Lee secretos con el SDK de Azure y la identidad que encuentre el entorno."""

    def __init__(self, vault_url: str) -> None:
        # Se importa aquí para que sin Key Vault no se carguen las librerías.
        from azure.keyvault.secrets import SecretClient

        self._vault_url = vault_url
        self._client = SecretClient(
            vault_url=vault_url, credential=credential_from_environment()
        )

    def get(self, name: str) -> str:
        from azure.core.exceptions import AzureError, ResourceNotFoundError
        from azure.identity import CredentialUnavailableError

        try:
            value = self._client.get_secret(name).value
        except ResourceNotFoundError as exc:
            raise KeyVaultUnavailableError(
                f"El secreto '{name}' no existe en {self._vault_url}."
            ) from exc
        except (AzureError, CredentialUnavailableError) as exc:
            # Solo el tipo: el mensaje de Azure podría incluir datos de la solicitud.
            raise KeyVaultUnavailableError(
                f"No se pudo leer el secreto '{name}' de {self._vault_url} "
                f"({type(exc).__name__}). Arranca con scripts/dev-up.sh después de "
                "`az login`; si ya pasó 1 hora, vuelve a ejecutarlo. Tu cuenta "
                "necesita el rol Key Vault Secrets User en el vault."
            ) from exc
        if not value:
            raise KeyVaultUnavailableError(f"El secreto '{name}' está vacío.")
        return value


# Punto de cambio para las pruebas: crea el lector a partir de la URL del vault.
ReaderFactory = Callable[[str], SecretReader]
reader_factory: ReaderFactory = AzureKeyVaultReader


class KeyVaultSettingsSource(PydanticBaseSettingsSource):
    """Fuente de configuración de pydantic-settings que trae los secretos del vault."""

    def __init__(self, settings_cls: type[BaseSettings], vault_url: str) -> None:
        super().__init__(settings_cls)
        self._vault_url = vault_url

    def get_field_value(
        self, field: FieldInfo, field_name: str
    ) -> tuple[Any, str, bool]:
        # Los valores se leen todos juntos en __call__.
        return None, field_name, False

    def __call__(self) -> dict[str, Any]:
        reader = reader_factory(self._vault_url)
        return {field: reader.get(secret) for field, secret in SECRETS_BY_FIELD.items()}
