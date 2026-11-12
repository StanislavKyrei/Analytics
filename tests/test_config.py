from core.config import Settings

SECRET_VALUES = {
    "DATABASE_URL": "postgresql+psycopg://user:db-pass-123@db:5432/geo",
    "DEEPSEEK_API_KEY": "sk-deepseek-secret",
    "TG_API_HASH": "tg-hash-secret",
    "BOT_TOKEN": "bot-token-secret",
}


def _clear_env(monkeypatch):
    for name in (
        "DATABASE_URL",
        "APP_TZ",
        "DEEPSEEK_API_KEY",
        "TG_API_ID",
        "TG_API_HASH",
        "TG_SESSION_PATH",
        "BOT_TOKEN",
        "NOTIFY_CHAT_ID",
        "ADMIN_URL",
        "PUBLISH_CHAT_ID",
        "POSTGRES_PASSWORD",
        "MCP_DB_PASSWORD",
    ):
        monkeypatch.delenv(name, raising=False)


def test_secrets_not_in_repr(monkeypatch):
    _clear_env(monkeypatch)
    for name, value in SECRET_VALUES.items():
        monkeypatch.setenv(name, value)

    settings = Settings()
    text = repr(settings) + str(settings)

    for value in SECRET_VALUES.values():
        assert value not in text
    # The secrets are still available explicitly.
    assert settings.deepseek_api_key.get_secret_value() == "sk-deepseek-secret"


def test_optional_settings_may_be_empty(monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", SECRET_VALUES["DATABASE_URL"])
    for name in ("DEEPSEEK_API_KEY", "TG_API_ID", "TG_API_HASH", "BOT_TOKEN", "NOTIFY_CHAT_ID"):
        monkeypatch.setenv(name, "")

    settings = Settings()

    assert settings.deepseek_api_key is None
    assert settings.tg_api_id is None
    assert settings.tg_api_hash is None
    assert settings.bot_token is None
    assert settings.notify_chat_id is None
    assert settings.app_tz == "Asia/Tbilisi"


def test_telegram_fields_are_still_read_for_the_import(monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", SECRET_VALUES["DATABASE_URL"])
    monkeypatch.setenv("TG_API_ID", "12345")
    monkeypatch.setenv("TG_API_HASH", "tg-hash-secret")
    monkeypatch.setenv("TG_SESSION_PATH", "/secrets/collector.session")
    monkeypatch.setenv("BOT_TOKEN", "bot-token-secret")
    monkeypatch.setenv("NOTIFY_CHAT_ID", "-1001")
    monkeypatch.setenv("PUBLISH_CHAT_ID", "-1002")

    settings = Settings()

    assert settings.tg_api_id == 12345
    assert settings.tg_api_hash.get_secret_value() == "tg-hash-secret"
    assert settings.tg_session_path == "/secrets/collector.session"
    assert settings.bot_token.get_secret_value() == "bot-token-secret"
    assert settings.notify_chat_id == "-1001"
    assert settings.publish_chat_id == "-1002"


def test_secrets_key_is_secret_and_optional(monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.delenv("SECRETS_KEY", raising=False)
    monkeypatch.setenv("DATABASE_URL", SECRET_VALUES["DATABASE_URL"])

    assert Settings().secrets_key is None

    monkeypatch.setenv("SECRETS_KEY", "")
    assert Settings().secrets_key is None

    monkeypatch.setenv("SECRETS_KEY", "my-key-material")
    settings = Settings()
    assert settings.secrets_key.get_secret_value() == "my-key-material"
    assert "my-key-material" not in repr(settings) + str(settings)


def test_admin_and_publish_settings(monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", SECRET_VALUES["DATABASE_URL"])

    settings = Settings()
    assert settings.admin_url == "http://127.0.0.1:8000"
    assert settings.publish_chat_id is None

    monkeypatch.setenv("ADMIN_URL", "http://127.0.0.1:9000")
    monkeypatch.setenv("PUBLISH_CHAT_ID", "@my_channel")
    settings = Settings()
    assert settings.admin_url == "http://127.0.0.1:9000"
    assert settings.publish_chat_id == "@my_channel"


def test_postgres_and_mcp_passwords_are_secret_and_optional(monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", SECRET_VALUES["DATABASE_URL"])

    settings = Settings()
    assert settings.postgres_password is None
    assert settings.mcp_db_password is None

    monkeypatch.setenv("POSTGRES_PASSWORD", "pg-owner-secret")
    monkeypatch.setenv("MCP_DB_PASSWORD", "")
    settings = Settings()
    assert settings.postgres_password.get_secret_value() == "pg-owner-secret"
    assert settings.mcp_db_password is None
    assert "pg-owner-secret" not in repr(settings) + str(settings)
