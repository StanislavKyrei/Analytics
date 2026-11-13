import json
from contextlib import nullcontext

from sqlalchemy import select

from core.db.models import LlmUsage
from core.llm_gateway import registry as reg
from core.llm_gateway.ping import main
from tests.test_llm_client import FakeClient, bad_request, make_response
from tests.test_llm_registry import env_settings, new_model, new_provider, seed_model_id


def factory(db):
    return lambda: nullcontext(db)


def test_ping_prints_and_records_usage(db, capsys):
    client = FakeClient(make_response(content='{"ok": true}', reasoning=7))
    code = main([], session_factory=factory(db), client=client)
    assert code == 0
    out = capsys.readouterr().out
    assert "Модель: DeepSeek Flash (deepseek-flash), провайдер DeepSeek" in out
    assert "вход 600" in out
    assert "кеш 400" in out
    assert "выход 200" in out
    assert "рассуждение 7" in out
    assert "$0.000" in out
    # the request asks for JSON in json mode with thinking disabled
    call = client.calls[0]
    assert call["response_format"] == {"type": "json_object"}
    assert call["extra_body"] == {"thinking": {"type": "disabled"}}
    assert "json" in (call["messages"][0]["content"] + call["messages"][1]["content"]).lower()
    assert json.loads(client.calls[0]["messages"][1]["content"].split("JSON: ")[1]) == {"ok": True}
    (row,) = db.scalars(select(LlmUsage)).all()
    assert row.purpose == "ping"
    assert row.priority == "daily"
    assert row.ok is True
    assert row.input_tokens == 600
    assert row.cached_tokens == 400
    assert row.output_tokens == 200
    assert row.model == "deepseek-flash"
    assert row.model_id == seed_model_id(db)


def test_ping_api_error_returns_1(db, capsys):
    client = FakeClient(bad_request())
    code = main([], session_factory=factory(db), client=client)
    assert code == 1
    captured = capsys.readouterr()
    assert "Ошибка пробного вызова" in captured.err
    assert captured.out == ""
    (row,) = db.scalars(select(LlmUsage)).all()
    assert row.ok is False


def test_ping_bad_json_returns_1(db, capsys):
    client = FakeClient(make_response(content="not json"))
    assert main([], session_factory=factory(db), client=client) == 1
    assert "Некорректный ответ" in capsys.readouterr().err


def test_ping_without_key_returns_1(db, monkeypatch, capsys):
    import core.llm_gateway.client as client_module

    monkeypatch.setattr(client_module, "_clients", {})
    monkeypatch.setattr(client_module, "get_settings", lambda: env_settings(None))
    assert main([], session_factory=factory(db)) == 1
    assert "нет ключа" in capsys.readouterr().err


def test_ping_model_option_uses_chosen_model(db, capsys):
    model = new_model(db, new_provider(db, name="Other"), name="other-1", label="Other One")
    client = FakeClient(make_response(content='{"ok": true}'))
    code = main(["--model", str(model.id)], session_factory=factory(db), client=client)
    assert code == 0
    out = capsys.readouterr().out
    assert "Модель: Other One (other-1), провайдер Other" in out
    assert client.calls[0]["model"] == "other-1"
    (row,) = db.scalars(select(LlmUsage)).all()
    assert row.model_id == model.id
    assert row.model == "other-1"


def test_ping_unknown_model_returns_1(db, capsys):
    client = FakeClient(make_response(content='{"ok": true}'))
    code = main(["--model", "999999"], session_factory=factory(db), client=client)
    assert code == 1
    captured = capsys.readouterr()
    assert "Ошибка пробного вызова" in captured.err
    assert "999999" in captured.err
    assert captured.out == ""
    assert client.calls == []
    assert db.scalars(select(LlmUsage)).all() == []


def test_ping_disabled_model_returns_1(db, capsys):
    model = new_model(db, new_provider(db, name="Other"), name="other-1", label="Other One")
    reg.set_model_enabled(db, model.id, False)
    client = FakeClient(make_response(content='{"ok": true}'))
    assert main(["--model", str(model.id)], session_factory=factory(db), client=client) == 1
    captured = capsys.readouterr()
    assert "other-1" in captured.err or "Other One" in captured.err
    assert client.calls == []
    assert db.scalars(select(LlmUsage)).all() == []
