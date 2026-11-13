from functools import lru_cache

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # Values come from environment variables (docker compose env_file).
    # Empty variables count as unset, so placeholders in .env are fine.
    model_config = SettingsConfigDict(env_ignore_empty=True, extra="ignore")

    database_url: SecretStr
    app_tz: str = "Asia/Tbilisi"

    deepseek_api_key: SecretStr | None = None
    # Telegram fields (tg_*, bot_token, notify_chat_id, publish_chat_id): only for the one-time
    # import into the database (core/env_import.py); nobody else reads them.
    tg_api_id: int | None = None
    tg_api_hash: SecretStr | None = None
    tg_session_path: str | None = None
    bot_token: SecretStr | None = None
    notify_chat_id: str | None = None
    # Base URL of the admin, used for links in bot notifications.
    admin_url: str = "http://127.0.0.1:8000"
    # Chat or channel where approved drafts are published (only for the one-time import).
    publish_chat_id: str | None = None
    # Optional explicit password of the read-only DB role mcp_reader. Without it the password is
    # derived from postgres_password (see mcp_server/db_role.py).
    mcp_db_password: SecretStr | None = None
    # Owner password of the db container; already in .env for docker compose.
    postgres_password: SecretStr | None = None
    # Optional key for encrypting secrets in the DB (core/secrets_box.py). Without it the key is
    # derived from postgres_password. Changing it makes stored secrets unreadable.
    secrets_key: SecretStr | None = None
    # Optional external monitor URL (healthchecks.io style), pinged at the end of every worker
    # tick; the URL contains a secret token, so it is redacted like other secrets.
    healthcheck_url: SecretStr | None = None


@lru_cache
def get_settings() -> Settings:
    return Settings()
