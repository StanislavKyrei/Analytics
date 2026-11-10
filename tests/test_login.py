import asyncio
from types import SimpleNamespace as NS

import pytest

from core.collector import login
from core.collector.telegram import interactive_login, missing_settings
from core.config import Settings

DB = "postgresql+psycopg://u:p@localhost/db"


def make_settings(**kw) -> Settings:
    return Settings(database_url=DB, _env_file=None, **kw)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("TG_API_ID", "TG_API_HASH", "TG_SESSION_PATH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DATABASE_URL", DB)


def test_missing_settings_lists_all_empty():
    assert missing_settings(make_settings()) == ["TG_API_ID", "TG_API_HASH", "TG_SESSION_PATH"]


def test_missing_settings_none_when_filled():
    s = make_settings(tg_api_id=1, tg_api_hash="h", tg_session_path="/x.session")
    assert missing_settings(s) == []


class FakeClient:
    def __init__(self):
        self.disconnected = False
        self.started_with = None

    async def start(self, phone, code_callback, password):
        self.started_with = (phone(), code_callback(), password())

    async def get_me(self):
        return NS(first_name="Ann", last_name=None, username="ann")

    async def disconnect(self):
        self.disconnected = True


def test_interactive_login_uses_callbacks_and_disconnects():
    s = make_settings(tg_api_id=1, tg_api_hash="h", tg_session_path="/x.session")
    client = FakeClient()
    answers = iter([" +995555 ", " 12345 "])
    who = asyncio.run(
        interactive_login(
            s,
            input_fn=lambda prompt: next(answers),
            getpass_fn=lambda prompt: "secret",
            client=client,
        )
    )
    assert client.started_with == ("+995555", "12345", "secret")
    assert client.disconnected
    assert who == "Ann (@ann)"


def test_interactive_login_requires_settings():
    with pytest.raises(RuntimeError, match="TG_API_ID"):
        asyncio.run(interactive_login(make_settings(), client=FakeClient()))


def test_main_empty_settings_returns_1(capsys):
    assert login.main() == 1
    err = capsys.readouterr().err
    assert "TG_API_ID" in err and "TG_API_HASH" in err and "TG_SESSION_PATH" in err


def test_main_success(monkeypatch, capsys):
    monkeypatch.setenv("TG_API_ID", "1")
    monkeypatch.setenv("TG_API_HASH", "h")
    monkeypatch.setenv("TG_SESSION_PATH", "/x.session")

    async def fake_login(settings):
        return "Ann"

    monkeypatch.setattr(login, "interactive_login", fake_login)
    assert login.main() == 0
    assert "Вход выполнен: Ann" in capsys.readouterr().out


def test_main_login_failure_returns_1(monkeypatch, capsys):
    monkeypatch.setenv("TG_API_ID", "1")
    monkeypatch.setenv("TG_API_HASH", "h")
    monkeypatch.setenv("TG_SESSION_PATH", "/x.session")

    async def fake_login(settings):
        raise ValueError("boom")

    monkeypatch.setattr(login, "interactive_login", fake_login)
    assert login.main() == 1
    assert "Не удалось войти" in capsys.readouterr().err
