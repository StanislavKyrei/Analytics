"""FastAPI dependencies: database session, settings, LLM, Bot API and Telegram login.

The admin touches Telegram only on an explicit button press in the "Разработчик" section.
"""

from collections.abc import Callable, Iterator
from types import ModuleType
from typing import Annotated

from fastapi import Depends
from sqlalchemy.orm import Session

from core import bot as core_bot
from core.bot import send_message
from core.config import Settings, get_settings
from core.db.session import SessionLocal
from core.llm_gateway import LLMResult, call_llm


def get_session() -> Iterator[Session]:
    with SessionLocal() as session:
        yield session


def get_app_settings() -> Settings:
    return get_settings()


SessionDep = Annotated[Session, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(get_app_settings)]


def get_llm() -> Callable[..., LLMResult]:
    """The LLM entry point for handlers that spend money; tests replace it with a fake."""
    return call_llm


LlmDep = Annotated[Callable[..., LLMResult], Depends(get_llm)]


def get_sender() -> Callable[..., int]:
    """The Bot API sender for publishing drafts; tests replace it with a fake."""
    return send_message


SenderDep = Annotated[Callable[..., int], Depends(get_sender)]


def get_bot_api() -> ModuleType:
    """Bot API for the "Разработчик" section (getMe, getChat, getChatMember, send_message,
    check_publish_target): the `core.bot` module; tests replace it with a fake."""
    return core_bot


BotApiDep = Annotated[ModuleType, Depends(get_bot_api)]


def get_tg_login() -> ModuleType:
    """Telegram login steps (send_code, sign_in_code, sign_in_password, all async) for an account
    that is not the active collector; tests replace it with a fake."""
    from core.collector import telegram  # Telethon is imported only when a login is started

    return telegram


TgLoginDep = Annotated[ModuleType, Depends(get_tg_login)]
