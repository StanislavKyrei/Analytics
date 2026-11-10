import json
import logging
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr

from core import bot
from core.bot import BotError, send_message

TOKEN = "123456:secret-token"


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def _ok(message_id=77):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "result": {"message_id": message_id}})

    return handler


def _settings(monkeypatch, token):
    secret = SecretStr(token) if token else None
    monkeypatch.setattr(bot, "get_settings", lambda: SimpleNamespace(bot_token=secret))


def test_send_message_returns_message_id_and_builds_request():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["method"] = request.method
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 42}})

    result = send_message("-100500", "Привет", token=TOKEN, client=_client(handler))

    assert result == 42
    assert seen["method"] == "POST"
    assert seen["url"] == f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    assert seen["body"] == {
        "chat_id": "-100500",
        "text": "Привет",
        "disable_web_page_preview": True,
    }


def test_long_text_is_truncated_with_ellipsis():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["text"] = json.loads(request.content)["text"]
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    send_message(1, "я" * 5000, token=TOKEN, client=_client(handler))

    assert len(seen["text"]) == 4096
    assert seen["text"].endswith("…")


def test_text_at_limit_is_not_changed():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["text"] = json.loads(request.content)["text"]
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    send_message(1, "a" * 4096, token=TOKEN, client=_client(handler))

    assert seen["text"] == "a" * 4096


def test_token_from_settings(monkeypatch):
    _settings(monkeypatch, TOKEN)
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 5}})

    assert send_message(1, "x", client=_client(handler)) == 5
    assert TOKEN in seen["url"]


@pytest.mark.parametrize("token", [None, ""])
def test_no_token_raises_bot_error(monkeypatch, token):
    _settings(monkeypatch, None)

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request expected without a token")

    with pytest.raises(BotError, match="BOT_TOKEN не задан"):
        send_message(1, "x", token=token, client=_client(handler))


def test_bot_api_error_uses_description():
    def handler(request: httpx.Request) -> httpx.Response:
        body = {"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}
        return httpx.Response(400, json=body)

    with pytest.raises(BotError, match="chat not found") as info:
        send_message(1, "x", token=TOKEN, client=_client(handler))

    assert TOKEN not in str(info.value)


def test_ok_false_with_http_200_is_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": False, "description": "Forbidden"})

    with pytest.raises(BotError, match="Forbidden"):
        send_message(1, "x", token=TOKEN, client=_client(handler))


def test_non_json_response_is_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="<html>Bad gateway</html>")

    with pytest.raises(BotError, match="502") as info:
        send_message(1, "x", token=TOKEN, client=_client(handler))

    assert TOKEN not in str(info.value)


def test_missing_message_id_is_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "result": {}})

    with pytest.raises(BotError, match="message_id"):
        send_message(1, "x", token=TOKEN, client=_client(handler))


def test_network_error_hides_token(caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot connect to {request.url}")

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(BotError) as info:
            send_message(1, "x", token=TOKEN, client=_client(handler))

    assert TOKEN not in str(info.value)
    assert info.value.__cause__ is None
    assert TOKEN not in caplog.text
