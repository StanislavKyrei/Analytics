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
    tg_api_id: int | None = None
    tg_api_hash: SecretStr | None = None
    tg_session_path: str | None = None
    bot_token: SecretStr | None = None
    notify_chat_id: str | None = None
    # Base URL of the admin, used for links in bot notifications.
    admin_url: str = "http://127.0.0.1:8000"
    # Chat or channel where approved drafts are published.
    publish_chat_id: str | None = None
    # Password of the read-only DB role mcp_reader (see mcp_server/db_role.py).
    mcp_db_password: SecretStr | None = None


@lru_cache
def get_settings() -> Settings:
    return Settings()
