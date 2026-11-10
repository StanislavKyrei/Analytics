import json
import logging
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime

import pytest
from pydantic import SecretStr
from sqlalchemy import select

from core.config import Settings
from core.db.models import Channel, Post, Setting
from core.db.settings import get_setting
from core.worker_status import (
    DEEPSEEK_LABELS,
    ERROR_TEXT_LIMIT,
    TELEGRAM_LABELS,
    build_status,
    redact,
    write_status,
)
from worker import main as worker_main

NOW = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)

SECRETS = {
    "deepseek_api_key": "sk-fake-deepseek-0001",
    "tg_api_hash": "fakehash0002abcdef",
    "bot_token": "123456:FAKE-bot-token-0003",
    "postgres_password": "fake-pg-password-0004",
    "mcp_db_password": "fake-mcp-password-0005",
}
CHATS = {"notify_chat_id": "-100777000111", "publish_chat_id": "-100888000222"}


def _settings(**overrides) -> Settings:
    values: dict = {"database_url": SecretStr("postgresql+psycopg://u:fake-db-pw@h/d")}
    values.update({k: SecretStr(v) for k, v in SECRETS.items()})
    values.update(CHATS)
    values.update(overrides)
    return Settings(**values)


def _status(db, settings=None, **kw):
    kw.setdefault("telegram", "ok")
    kw.setdefault("auth_failed", False)
    kw.setdefault("last_error", None)
    return build_status(settings or _settings(), db, now=NOW, **kw)


def test_status_with_everything_set(db):
    status = _status(db)
    assert status["ts"] == NOW.isoformat()
    assert status["telegram"] == "ok"
    assert status["deepseek"] == "ok"
    assert (status["bot"], status["notify_chat"], status["publish_chat"]) == (True, True, True)
    assert status["last_error"] is None
    assert isinstance(status["posts_new"], int) and isinstance(status["posts_error"], int)


@pytest.mark.parametrize("code", ["no_credentials", "no_session", "not_authorized"])
def test_telegram_code_is_passed_through_and_has_a_label(db, code):
    assert _status(db, telegram=code)["telegram"] == code
    assert code in TELEGRAM_LABELS


def test_deepseek_no_key(db):
    status = _status(db, _settings(deepseek_api_key=None))
    assert status["deepseek"] == "no_key"
    status = _status(db, _settings(deepseek_api_key=SecretStr("  ")))
    assert status["deepseek"] == "no_key"


def test_deepseek_rejected_when_auth_failed(db):
    assert _status(db, auth_failed=True)["deepseek"] == "rejected"


def test_no_key_wins_over_auth_failed(db):
    assert _status(db, _settings(deepseek_api_key=None), auth_failed=True)["deepseek"] == "no_key"


def test_labels_cover_all_codes():
    assert set(TELEGRAM_LABELS) == {"ok", "no_credentials", "no_session", "not_authorized"}
    assert set(DEEPSEEK_LABELS) == {"ok", "no_key", "rejected"}
    assert TELEGRAM_LABELS["no_credentials"] == "не заданы TG_API_ID и TG_API_HASH"
    assert DEEPSEEK_LABELS["rejected"] == "ключ не принят"


def test_bot_and_chats_flags_when_not_set(db):
    settings = _settings(bot_token=None, notify_chat_id=None, publish_chat_id="")
    status = _status(db, settings)
    assert (status["bot"], status["notify_chat"], status["publish_chat"]) == (False, False, False)


def test_bot_and_chats_flags_are_independent(db):
    status = _status(db, _settings(publish_chat_id=None))
    assert (status["bot"], status["notify_chat"], status["publish_chat"]) == (True, True, False)


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"deepseek_api_key": None},
        {"bot_token": None, "notify_chat_id": None},
    ],
)
def test_json_has_no_secret_values(db, overrides):
    settings = _settings(**overrides)
    present = [v for k, v in SECRETS.items() if k not in overrides]
    status = _status(
        db,
        settings,
        telegram="not_authorized",
        auth_failed=True,
        last_error=("extraction", "boom " + " ".join(present)),
    )
    dumped = json.dumps(status, ensure_ascii=False)
    for value in present:
        assert value not in dumped
    for key, value in CHATS.items():
        if key not in overrides:
            assert value not in dumped
    assert "fake-db-pw" not in dumped


def test_redact_replaces_secrets_and_cuts_length():
    settings = _settings()
    text = f"bad key {SECRETS['deepseek_api_key']} and {SECRETS['bot_token']}"
    out = redact(text, settings)
    assert out == "bad key *** and ***"
    assert len(redact("x" * 1000, settings)) == ERROR_TEXT_LIMIT == 300


def test_redact_skips_empty_secrets():
    settings = _settings(deepseek_api_key=SecretStr(""), tg_api_hash=None)
    assert redact("plain text", settings) == "plain text"


def test_redact_before_cut_so_cut_secret_does_not_leak():
    settings = _settings()
    key = SECRETS["deepseek_api_key"]
    out = redact("a" * 290 + key, settings)
    assert key[:8] not in out
    assert out == "a" * 290 + "***"


def test_last_error_with_key_in_text_is_redacted(db):
    key = SECRETS["deepseek_api_key"]
    status = _status(db, last_error=("digest", f"Invalid key {key}"))
    assert status["last_error"] == {
        "step": "digest",
        "text": "Invalid key ***",
        "at": NOW.isoformat(),
    }


def test_last_error_of_previous_tick_is_kept(db):
    old = {"step": "extraction", "text": "old", "at": "2026-11-10T11:00:00+00:00"}
    write_status(db, _status(db, last_error=("extraction", "old")))
    write_status(db, {**get_setting(db, "worker_status"), "last_error": old})

    status = _status(db)
    assert status["last_error"] == old
    write_status(db, status)
    assert get_setting(db, "worker_status")["last_error"] == old


def test_new_error_replaces_previous(db):
    write_status(db, _status(db, last_error=("extraction", "old")))
    status = _status(db, last_error=("digest", "new"))
    assert status["last_error"]["step"] == "digest"
    assert status["last_error"]["text"] == "new"


def test_posts_counts(db):
    channel = Channel(tg_id=990001, username="chws", status="active")
    db.add(channel)
    db.flush()
    before = _status(db)
    for n, st in enumerate(["new", "new", "error", "done"], start=1):
        db.add(Post(channel_id=channel.id, tg_msg_id=n, date=NOW, text="t", status=st))
    db.flush()
    after = _status(db)
    assert after["posts_new"] - before["posts_new"] == 2
    assert after["posts_error"] - before["posts_error"] == 1


def test_write_status_upserts_one_row(db):
    write_status(db, _status(db, telegram="no_session"))
    write_status(db, _status(db, telegram="ok"))
    rows = db.scalars(select(Setting).where(Setting.key == "worker_status")).all()
    assert len(rows) == 1
    assert rows[0].value["telegram"] == "ok"


def _record(db, **kw):
    kw.setdefault("telegram", "ok")
    kw.setdefault("llm", None)
    kw.setdefault("collector_error", None)
    worker_main.record_status(_settings(), lambda: nullcontext(db), now=NOW, **kw)
    return get_setting(db, "worker_status")


def test_record_status_uses_llm_result(db):
    llm = worker_main.LLMStepsResult(auth_failed=True, last_error=("digest", "Ключ не принят"))
    status = _record(db, llm=llm, telegram="no_session")
    assert status["telegram"] == "no_session"
    assert status["deepseek"] == "rejected"
    assert status["last_error"]["step"] == "digest"


def test_record_status_collector_error(db):
    status = _record(db, collector_error="connection lost " + SECRETS["tg_api_hash"])
    assert status["last_error"]["step"] == "collector"
    assert status["last_error"]["text"] == "connection lost ***"


def test_record_status_llm_error_wins_over_collector(db):
    llm = worker_main.LLMStepsResult(last_error=("extraction", "bad"))
    status = _record(db, llm=llm, collector_error="net")
    assert status["last_error"]["step"] == "extraction"


def test_record_status_write_failure_is_logged_not_raised(caplog):
    @contextmanager
    def broken():
        raise RuntimeError("db is down")
        yield

    with caplog.at_level(logging.ERROR, logger="worker"):
        worker_main.record_status(
            _settings(), broken, telegram="ok", llm=None, collector_error=None, now=NOW
        )
    assert "writing worker status failed" in caplog.text
