import hashlib
import hmac
import json
import logging
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from urllib.parse import quote, quote_plus

import pytest
from pydantic import SecretStr
from sqlalchemy import select

from core.config import Settings
from core.db.models import Channel, Post, Setting
from core.db.settings import get_setting, set_setting
from core.llm_gateway import registry as reg
from core.telegram_setup import (
    create_account,
    create_bot,
    create_target,
    set_notify_route,
)
from core.worker_status import (
    DEEPSEEK_LABELS,
    ERROR_TEXT_LIMIT,
    TELEGRAM_LABELS,
    build_status,
    db_size_bytes,
    redact,
    write_status,
)
from tests.test_llm_registry import env_settings, new_model, new_provider, route
from worker import main as worker_main

NOW = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)

SECRETS = {
    "deepseek_api_key": "sk-fake-deepseek-0001",
    "postgres_password": "fake-pg-password-0004",
    "mcp_db_password": "fake-mcp-password-0005",
}
# Secrets that live in the database (encrypted), not in the environment.
DB_API_HASH = "fakehash0002abcdef"
DB_BOT_TOKEN = "123456:FAKE-bot-token-0003"
CHAT_ID = "-100888000222"


def _settings(**overrides) -> Settings:
    values: dict = {"database_url": SecretStr("postgresql+psycopg://u:fake-db-pw@h/d")}
    values.update({k: SecretStr(v) for k, v in SECRETS.items()})
    values.update(overrides)
    return Settings(**values)


def _status(db, settings=None, **kw):
    kw.setdefault("telegram", "ok")
    kw.setdefault("auth_failed", False)
    kw.setdefault("last_error", None)
    return build_status(settings or _settings(), db, now=NOW, **kw)


def _flags(status):
    return tuple(status[k] for k in ("bot", "urgent_chat", "digest_chat", "publish_chat"))


def _setup_all(db):
    """A bot, a publish target (default), a notify target in both routes, an account."""
    bot = create_bot(db, title="Бот", token=DB_BOT_TOKEN, username="my_bot")
    create_target(db, kind="publish", chat_id=CHAT_ID, title="Канал", bot_id=bot.id)
    notify = create_target(db, kind="notify", chat_id="-100777000111", title="Чат", bot_id=bot.id)
    set_notify_route(db, "urgent", notify.id)
    set_notify_route(db, "digest", notify.id)
    create_account(db, title="Акк", api_id=1, api_hash=DB_API_HASH, phone="+995555123412")
    return bot, notify


def test_status_with_everything_set(db):
    _setup_all(db)
    status = _status(db)
    assert status["ts"] == NOW.isoformat()
    assert status["telegram"] == "ok"
    assert status["deepseek"] == "ok"
    assert _flags(status) == (True, True, True, True)
    assert "notify_chat" not in status
    assert status["last_error"] is None
    assert isinstance(status["posts_new"], int) and isinstance(status["posts_error"], int)


@pytest.mark.parametrize("code", ["no_account", "not_authorized", "secret_unreadable"])
def test_telegram_code_is_passed_through_and_has_a_label(db, code):
    assert _status(db, telegram=code)["telegram"] == code
    assert code in TELEGRAM_LABELS


def test_deepseek_no_key(db):
    # the seeded model has no key in the database: only DEEPSEEK_API_KEY of the environment
    status = _status(db, _settings(deepseek_api_key=None))
    assert status["deepseek"] == "no_key"


def test_deepseek_no_key_if_routed_model_is_not_ready(db):
    env = env_settings("sk-env-key")  # the seeded default model is ready through the environment
    provider = new_provider(db, key="sk-other-provider-key")
    model = new_model(db, provider)
    reg.save_routes(db, route(db, extraction=model.id))
    assert _status(db, env)["deepseek"] == "ok"

    provider.api_key_enc = None  # the extraction model (not default) lost its key
    db.flush()
    assert _status(db, env)["deepseek"] == "no_key"
    assert _status(db, env, auth_failed=True)["deepseek"] == "no_key"


def test_deepseek_no_key_if_routed_model_is_disabled(db):
    env = env_settings("sk-env-key")
    provider = new_provider(db)
    model = new_model(db, provider)
    reg.save_routes(db, route(db, digest=model.id))
    model.is_enabled = False
    db.flush()
    assert _status(db, env)["deepseek"] == "no_key"


def test_deepseek_no_key_without_default_route(db):
    set_setting(db, "llm_routes", {})
    assert _status(db)["deepseek"] == "no_key"


def test_last_error_hides_provider_key(db):
    key = "sk-provider-secret-key-777"
    new_provider(db, key=key)
    status = _status(db, last_error=("extraction", f"Incorrect API key: {key}"))
    assert status["last_error"]["text"] == "Incorrect API key: ***"
    assert key not in json.dumps(status)


def test_deepseek_rejected_when_auth_failed(db):
    assert _status(db, auth_failed=True)["deepseek"] == "rejected"


def test_no_key_wins_over_auth_failed(db):
    assert _status(db, _settings(deepseek_api_key=None), auth_failed=True)["deepseek"] == "no_key"


def test_labels_cover_all_codes():
    assert set(TELEGRAM_LABELS) == {
        "ok",
        "no_account",
        "not_authorized",
        "secret_unreadable",
        "flood_wait",
    }
    assert set(DEEPSEEK_LABELS) == {"ok", "no_key", "rejected"}
    assert TELEGRAM_LABELS["flood_wait"] == "Telegram просит паузу (FloodWait)"
    assert TELEGRAM_LABELS["no_account"] == "нет активного аккаунта"
    assert DEEPSEEK_LABELS["rejected"] == "ключ не принят"
    assert DEEPSEEK_LABELS["no_key"] == "модель не готова (нет ключа или выключена)"


def test_flags_when_nothing_in_database(db):
    # the environment no longer matters: the fields of the old .env variables are ignored
    settings = _settings(
        bot_token=SecretStr("env-token"), notify_chat_id="-1", publish_chat_id="-2"
    )
    assert _flags(_status(db, settings)) == (False, False, False, False)


def test_flags_are_independent(db):
    bot = create_bot(db, title="Бот", token=DB_BOT_TOKEN, username=None)
    assert _flags(_status(db)) == (True, False, False, False)

    notify = create_target(db, kind="notify", chat_id="-1001", title="Чат", bot_id=bot.id)
    set_notify_route(db, "urgent", notify.id)
    assert _flags(_status(db)) == (True, True, False, False)

    set_notify_route(db, "urgent", None)
    set_notify_route(db, "digest", notify.id)
    assert _flags(_status(db)) == (True, False, True, False)

    create_target(db, kind="publish", chat_id=CHAT_ID, title="Канал", bot_id=bot.id)
    assert _flags(_status(db)) == (True, False, True, True)


@pytest.mark.parametrize("overrides", [{}, {"deepseek_api_key": None}])
def test_json_has_no_secret_values(db, overrides):
    _setup_all(db)
    settings = _settings(**overrides)
    present = [v for k, v in SECRETS.items() if k not in overrides] + [DB_API_HASH, DB_BOT_TOKEN]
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
    for chat in (CHAT_ID, "-100777000111"):
        assert chat not in dumped
    assert "fake-db-pw" not in dumped


def test_database_secrets_are_redacted_in_last_error(db):
    _setup_all(db)
    status = _status(db, last_error=("collector", f"auth {DB_API_HASH} / bot {DB_BOT_TOKEN}"))
    assert status["last_error"]["text"] == "auth *** / bot ***"


def test_database_secret_is_redacted_before_the_cut(db):
    _setup_all(db)
    text = "a" * 290 + DB_BOT_TOKEN
    status = _status(db, last_error=("collector", text))
    assert status["last_error"]["text"] == "a" * 290 + "***"


def test_redact_replaces_secrets_and_cuts_length():
    settings = _settings()
    text = f"bad key {SECRETS['deepseek_api_key']} and {SECRETS['postgres_password']}"
    out = redact(text, settings)
    assert out == "bad key *** and ***"
    assert len(redact("x" * 1000, settings)) == ERROR_TEXT_LIMIT == 300


def test_redact_extra_secrets_and_env_tg_fields_are_not_known():
    settings = _settings(tg_api_hash=SecretStr("env-hash"), bot_token=SecretStr("env-token"))
    out = redact("db-secret env-hash env-token", settings, extra=["db-secret", "", "  "])
    assert out == "*** env-hash env-token"


URL_PASSWORD = "p@ss w:rd/9"


def _derived(base: str, label: bytes) -> str:
    return hmac.new(base.encode(), label, hashlib.sha256).hexdigest()


def _url_forms(password: str) -> list[str]:
    return [password, quote(password, safe=""), quote_plus(password)]


@pytest.mark.parametrize(
    ("overrides", "secret"),
    [
        ({"secrets_key": SecretStr("fake-secrets-key-0006")}, "fake-secrets-key-0006"),
        (
            {"secrets_key": None},
            _derived(SECRETS["postgres_password"], b"geo-analytics/secrets"),
        ),
        (
            {"mcp_db_password": None},
            _derived(SECRETS["postgres_password"], b"geo-analytics/mcp_reader"),
        ),
        *[
            (
                {
                    "database_url": SecretStr(
                        f"postgresql+psycopg://u:{quote(URL_PASSWORD, safe='')}@h/d"
                    )
                },
                form,
            )
            for form in _url_forms(URL_PASSWORD)
        ],
    ],
)
def test_redact_covers_every_secret_value(overrides, secret):
    settings = _settings(**overrides)
    assert redact(f"error: {secret} happened", settings) == "error: *** happened"


def test_last_error_hides_url_encoded_database_password(db):
    url = f"postgresql+psycopg://u:{quote(URL_PASSWORD, safe='')}@h/d"
    settings = _settings(database_url=SecretStr(url))
    status = _status(db, settings, last_error=("digest", f"conn {url} failed"))
    assert quote(URL_PASSWORD, safe="") not in status["last_error"]["text"]
    assert status["last_error"]["text"] == "conn postgresql+psycopg://u:***@h/d failed"


def test_redact_survives_unparsable_database_url():
    settings = _settings(database_url=SecretStr("not a url"), secrets_key=None)
    assert redact("plain", settings) == "plain"


def test_redact_skips_empty_secrets():
    settings = _settings(deepseek_api_key=SecretStr(""))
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


def test_status_disk_fields_from_disk_usage(db):
    seen = []

    def fake(path):
        seen.append(path)
        return SimpleNamespace(total=100 * 1024**3, used=0, free=12_345_678_901)

    status = _status(db, disk_usage=fake)
    assert seen == ["/"]
    assert status["disk_free_pct"] == 11.5
    assert status["disk_free_gb"] == 11.5


def test_status_disk_failure_gives_none_and_status_is_still_built(db):
    def broken(path):
        raise OSError("no disk")

    status = _status(db, disk_usage=broken)
    assert status["disk_free_pct"] is None and status["disk_free_gb"] is None
    assert status["telegram"] == "ok"
    zero = _status(db, disk_usage=lambda p: SimpleNamespace(total=0, used=0, free=0))
    assert zero["disk_free_pct"] is None


def test_status_db_size_is_positive_and_json_serializable(db):
    status = _status(db)
    assert isinstance(status["db_size_bytes"], int) and status["db_size_bytes"] > 0
    json.dumps(status)


def test_status_db_size_failure_gives_none(db, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("x")

    monkeypatch.setattr(db, "scalar", boom)
    assert db_size_bytes(db) is None


def test_write_status_upserts_one_row(db):
    write_status(db, _status(db, telegram="no_account"))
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
    status = _record(db, llm=llm, telegram="no_account")
    assert status["telegram"] == "no_account"
    assert status["deepseek"] == "rejected"
    assert status["last_error"]["step"] == "digest"


def test_record_status_collector_error(db):
    _setup_all(db)
    status = _record(db, collector_error="connection lost " + DB_API_HASH)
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


def test_record_status_returns_written_status(db):
    status = _record(db, telegram="no_account")
    assert status == worker_main.record_status(
        _settings(),
        lambda: nullcontext(db),
        telegram="no_account",
        llm=None,
        collector_error=None,
        now=NOW,
    )
    assert status["telegram"] == "no_account"


def test_record_status_returns_none_on_failure():
    @contextmanager
    def broken():
        raise RuntimeError("db is down")
        yield

    assert (
        worker_main.record_status(
            _settings(), broken, telegram="ok", llm=None, collector_error=None, now=NOW
        )
        is None
    )


def test_send_alerts_passes_status_and_commits(db, monkeypatch):
    calls = []

    def fake_check(session, status, **kw):
        calls.append((session, status, kw))
        return ["telegram"]

    monkeypatch.setattr(worker_main, "check_and_send", fake_check)
    status = {"telegram": "no_account"}
    assert worker_main._send_alerts(lambda: nullcontext(db), status, NOW) == ["telegram"]
    assert len(calls) == 1
    assert calls[0][0] is db
    assert calls[0][1] is status
    assert calls[0][2]["now"] == NOW


def test_send_alerts_without_status_is_skipped(db, monkeypatch):
    def fail(*a, **kw):
        raise AssertionError("must not be called")

    monkeypatch.setattr(worker_main, "check_and_send", fail)
    assert worker_main._send_alerts(lambda: nullcontext(db), None, NOW) == []


def test_send_alerts_exception_is_logged_not_raised(db, monkeypatch, caplog):
    def boom(*a, **kw):
        raise RuntimeError("send exploded")

    monkeypatch.setattr(worker_main, "check_and_send", boom)
    with caplog.at_level(logging.ERROR, logger="worker"):
        assert worker_main._send_alerts(lambda: nullcontext(db), {"telegram": "ok"}, NOW) == []
    assert "sending urgent alerts failed" in caplog.text


def test_tick_sends_alerts_with_recorded_status_and_survives_failure(monkeypatch, caplog):
    status = {"telegram": "not_authorized"}
    seen = []

    async def fake_run_tick(*a, **kw):
        return SimpleNamespace(
            telegram="not_authorized", resolved=0, backfilled=0, polled=0, rechecked=0, errors=0
        )

    def boom(session, st, **kw):
        seen.append(st)
        raise RuntimeError("send exploded")

    monkeypatch.setattr(worker_main, "run_tick", fake_run_tick)
    monkeypatch.setattr(worker_main, "run_llm_steps", lambda *a, **kw: None)
    monkeypatch.setattr(worker_main, "record_status", lambda *a, **kw: status)
    monkeypatch.setattr(worker_main, "check_and_send", boom)
    with caplog.at_level(logging.ERROR, logger="worker"):
        worker_main.tick()
    assert seen == [status]
    assert "sending urgent alerts failed" in caplog.text


def test_status_has_secrets_key_fallback_flag(db):
    assert _status(db, _settings())["secrets_key_fallback"] is True
    explicit = _settings(secrets_key=SecretStr("explicit-key"))
    assert _status(db, explicit)["secrets_key_fallback"] is False


def test_worker_warns_once_about_fallback_key(caplog):
    with caplog.at_level(logging.WARNING, logger="worker"):
        worker_main.warn_if_fallback_key(_settings())
    assert len(caplog.records) == 1
    assert "SECRETS_KEY" in caplog.text
    assert SECRETS["postgres_password"] not in caplog.text
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="worker"):
        worker_main.warn_if_fallback_key(_settings(secrets_key=SecretStr("explicit-key")))
    assert caplog.records == []


def test_status_counts_posts_expired_without_digest(db):
    from datetime import timedelta

    from core.db.models import Extraction, PromptSnapshot
    from core.digest.input import MAX_AGE

    channel = Channel(tg_id=990002, username="chexp", status="active")
    db.add(channel)
    db.add(PromptSnapshot(hash="ws-expired", text="p"))
    db.flush()
    before = _status(db)["digest_expired_7d"]
    # left the window 6 days ago: counted; 8 days ago: not counted
    for n, days in enumerate([6, 8], start=1):
        post = Post(
            channel_id=channel.id,
            tg_msg_id=n,
            date=NOW,
            created_at=NOW - MAX_AGE - timedelta(days=days),
            text="t",
            status="done",
        )
        db.add(post)
        db.flush()
        db.add(
            Extraction(
                post_id=post.id,
                snapshot_hash="ws-expired",
                model="m",
                data={"summary": "s"},
                is_current=True,
            )
        )
    db.flush()
    assert _status(db)["digest_expired_7d"] - before == 1
