"""Secretos desde Azure Key Vault, con un vault falso (sin red ni Azure)."""

import stat

import pytest
from azure.core.exceptions import ClientAuthenticationError, ResourceNotFoundError
from sqlalchemy.engine import make_url

from app.config import export_mysql_secret, key_vault
from app.config.settings import Settings

VAULT_URL = "https://kv-pokearena-dev.vault.azure.net/"
VAULT_JWT = "j" * 64
VAULT_MYSQL_PASSWORD = "p@ss:w/rd del vault"


class FakeVault:
    """Lector en memoria: anota qué secretos se pidieron y a qué vault."""

    def __init__(self, secrets: dict[str, str] | None = None, error=None) -> None:
        self.secrets = (
            {"jwt-secret": VAULT_JWT, "mysql-password": VAULT_MYSQL_PASSWORD}
            if secrets is None
            else secrets
        )
        self.error = error
        self.urls: list[str] = []
        self.requested: list[str] = []

    def factory(self, vault_url: str) -> "FakeVault":
        self.urls.append(vault_url)
        return self

    def get(self, name: str) -> str:
        self.requested.append(name)
        if self.error is not None:
            raise self.error
        return self.secrets[name]


@pytest.fixture
def vault(monkeypatch: pytest.MonkeyPatch) -> FakeVault:
    fake = FakeVault()
    monkeypatch.setattr(key_vault, "reader_factory", fake.factory)
    return fake


@pytest.fixture
def base_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Configuración mínima, sin secretos ni vault."""
    for name in ("KEY_VAULT_URL", "MYSQL_PASSWORD", "JWT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MYSQL_URL", "mysql+pymysql://pokearena@mysql:3306/pokearena")
    monkeypatch.setenv("MONGO_URL", "mongodb://mongo:27017")
    monkeypatch.setenv("REDIS_URL", "redis://redis:6379/0")


def load() -> Settings:
    return Settings(_env_file=None)


def test_secrets_come_from_the_vault(
    monkeypatch: pytest.MonkeyPatch, base_env: None, vault: FakeVault
) -> None:
    monkeypatch.setenv("KEY_VAULT_URL", VAULT_URL)
    settings = load()
    assert vault.urls == [VAULT_URL]
    assert set(vault.requested) == {"jwt-secret", "mysql-password"}
    assert settings.jwt_secret == VAULT_JWT
    # La contraseña se agrega a la URL, aunque tenga caracteres especiales.
    url = make_url(settings.mysql_url)
    assert url.password == VAULT_MYSQL_PASSWORD
    assert (url.username, url.host, url.database) == ("pokearena", "mysql", "pokearena")


def test_vault_wins_over_values_left_in_the_environment(
    monkeypatch: pytest.MonkeyPatch, base_env: None, vault: FakeVault
) -> None:
    monkeypatch.setenv("KEY_VAULT_URL", VAULT_URL)
    monkeypatch.setenv("JWT_SECRET", "x" * 40)
    monkeypatch.setenv("MYSQL_PASSWORD", "vieja")
    settings = load()
    assert settings.jwt_secret == VAULT_JWT
    assert make_url(settings.mysql_url).password == VAULT_MYSQL_PASSWORD


def test_without_vault_the_environment_is_used(
    monkeypatch: pytest.MonkeyPatch, base_env: None, vault: FakeVault
) -> None:
    monkeypatch.setenv("KEY_VAULT_URL", "  ")
    monkeypatch.setenv("JWT_SECRET", "e" * 40)
    monkeypatch.setenv("MYSQL_PASSWORD", "local")
    settings = load()
    assert vault.urls == []
    assert settings.key_vault_url is None
    assert settings.jwt_secret == "e" * 40
    assert make_url(settings.mysql_url).password == "local"


def test_an_empty_password_leaves_the_url_unchanged(
    monkeypatch: pytest.MonkeyPatch, base_env: None
) -> None:
    monkeypatch.setenv("JWT_SECRET", "e" * 40)
    monkeypatch.setenv("MYSQL_PASSWORD", "")
    monkeypatch.setenv("MYSQL_URL", "mysql+pymysql://u:p@db/x")
    assert load().mysql_url == "mysql+pymysql://u:p@db/x"


def test_vault_failure_stops_startup_without_showing_secrets(
    monkeypatch: pytest.MonkeyPatch, base_env: None, vault: FakeVault
) -> None:
    monkeypatch.setenv("KEY_VAULT_URL", VAULT_URL)
    monkeypatch.setenv("JWT_SECRET", "x" * 40)
    vault.error = key_vault.KeyVaultUnavailableError("sin acceso al vault")
    with pytest.raises(key_vault.KeyVaultUnavailableError, match="sin acceso"):
        load()


class FakeSecretClient:
    def __init__(self, result) -> None:
        self.result = result

    def get_secret(self, name: str):
        if isinstance(self.result, Exception):
            raise self.result
        return type("Secret", (), {"value": self.result})()


def azure_reader(result) -> key_vault.AzureKeyVaultReader:
    """El lector real con un cliente falso, sin pedir credenciales a Azure."""
    reader = object.__new__(key_vault.AzureKeyVaultReader)
    reader._vault_url = VAULT_URL
    reader._client = FakeSecretClient(result)
    return reader


def test_azure_reader_returns_the_secret_value() -> None:
    assert azure_reader("valor").get("jwt-secret") == "valor"


@pytest.mark.parametrize(
    "result, text",
    [
        (ResourceNotFoundError("no existe"), "no existe en"),
        (ClientAuthenticationError("token inválido"), "ClientAuthenticationError"),
        ("", "está vacío"),
        (None, "está vacío"),
    ],
)
def test_azure_reader_explains_each_failure(result, text: str) -> None:
    with pytest.raises(key_vault.KeyVaultUnavailableError, match=text) as error:
        azure_reader(result).get("mysql-password")
    # El mensaje de Azure no se copia: podría traer datos de la solicitud.
    assert "token inválido" not in str(error.value)


def test_mysql_password_is_exported_from_the_vault(tmp_path, vault: FakeVault) -> None:
    path = export_mysql_secret.export(tmp_path, {"KEY_VAULT_URL": VAULT_URL})
    assert path.read_text(encoding="utf-8") == VAULT_MYSQL_PASSWORD
    assert vault.requested == ["mysql-password"]
    assert stat.S_IMODE(path.stat().st_mode) == 0o644


def test_mysql_password_is_exported_from_the_environment(
    tmp_path, vault: FakeVault
) -> None:
    path = export_mysql_secret.export(tmp_path, {"MYSQL_PASSWORD": "local"})
    assert path.read_text(encoding="utf-8") == "local"
    assert vault.urls == []


def test_export_fails_without_vault_or_password(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    for name in ("KEY_VAULT_URL", "MYSQL_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    assert export_mysql_secret.main(["prog", str(tmp_path)]) == 1
    assert "KEY_VAULT_URL" in capsys.readouterr().err
    assert not (tmp_path / export_mysql_secret.PASSWORD_FILE).exists()


def test_export_never_prints_the_password(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys, vault: FakeVault
) -> None:
    monkeypatch.setenv("KEY_VAULT_URL", VAULT_URL)
    assert export_mysql_secret.main(["prog", str(tmp_path)]) == 0
    output = capsys.readouterr()
    assert VAULT_MYSQL_PASSWORD not in output.out + output.err
    assert "Key Vault" in output.out


def test_access_token_from_dev_up_is_used_as_is() -> None:
    credential = key_vault.credential_from_environment(
        {
            key_vault.ACCESS_TOKEN_ENV: "token-de-prueba",
            key_vault.ACCESS_TOKEN_EXPIRES_ENV: "1900000000",
        }
    )
    assert isinstance(credential, key_vault.AccessTokenCredential)
    token = credential.get_token("https://vault.azure.net/.default")
    assert (token.token, token.expires_on) == ("token-de-prueba", 1900000000)


def test_access_token_without_expiry_assumes_one_hour(monkeypatch) -> None:
    monkeypatch.setattr(key_vault.time, "time", lambda: 1000)
    credential = key_vault.credential_from_environment(
        {key_vault.ACCESS_TOKEN_ENV: "token-de-prueba"}
    )
    assert credential.get_token().expires_on == 1000 + key_vault.DEFAULT_TOKEN_SECONDS


def test_without_token_uses_default_azure_credential() -> None:
    from azure.identity import DefaultAzureCredential

    credential = key_vault.credential_from_environment({})
    assert isinstance(credential, DefaultAzureCredential)


def test_reader_uses_the_access_token(monkeypatch: pytest.MonkeyPatch) -> None:
    import azure.keyvault.secrets

    received = {}

    def fake_client(**kwargs):
        received.update(kwargs)
        return object()

    monkeypatch.setattr(azure.keyvault.secrets, "SecretClient", fake_client)
    monkeypatch.setenv(key_vault.ACCESS_TOKEN_ENV, "token-de-prueba")
    key_vault.AzureKeyVaultReader(VAULT_URL)
    assert received["vault_url"] == VAULT_URL
    assert isinstance(received["credential"], key_vault.AccessTokenCredential)
