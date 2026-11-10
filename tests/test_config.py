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
