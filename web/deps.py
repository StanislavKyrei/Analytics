"""FastAPI dependencies: database session and settings. The admin never talks to Telegram."""

from collections.abc import Callable, Iterator
from typing import Annotated

from fastapi import Depends
from sqlalchemy.orm import Session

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
