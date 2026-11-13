import json
import logging
from types import SimpleNamespace

import httpx
import pytest

from core import bot
from core.bot import BotError, send_message

TOKEN = "123456:secret-token"


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def _ok(message_id=77):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "result": {"message_id": message_id}})

    return handler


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


def test_token_is_required_keyword():
    with pytest.raises(TypeError):
        send_message(1, "x")  # no fallback to the environment


def test_empty_token_raises_bot_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request expected without a token")

    with pytest.raises(BotError, match="Токен бота не задан"):
        send_message(1, "x", token="", client=_client(handler))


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


def _recording(result, seen):
    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["method"] = request.method
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"ok": True, "result": result})

    return _client(handler)


def test_get_me_builds_request():
    seen = {}
    result = bot.get_me(TOKEN, client=_recording({"id": 9, "username": "my_bot"}, seen))

    assert result == {"id": 9, "username": "my_bot"}
    assert seen["url"] == f"https://api.telegram.org/bot{TOKEN}/getMe"
    assert seen["body"] == {}


def test_get_chat_builds_request():
    seen = {}
    result = bot.get_chat(TOKEN, "-100500", client=_recording({"id": -100500, "title": "T"}, seen))

    assert result["title"] == "T"
    assert seen["url"] == f"https://api.telegram.org/bot{TOKEN}/getChat"
    assert seen["body"] == {"chat_id": "-100500"}


def test_get_chat_member_builds_request():
    seen = {}
    result = bot.get_chat_member(TOKEN, "-100500", 9, client=_recording({"status": "member"}, seen))

    assert result == {"status": "member"}
    assert seen["url"] == f"https://api.telegram.org/bot{TOKEN}/getChatMember"
    assert seen["body"] == {"chat_id": "-100500", "user_id": 9}


@pytest.mark.parametrize(
    "call",
    [
        lambda c: bot.get_me(TOKEN, client=c),
        lambda c: bot.get_chat(TOKEN, 1, client=c),
        lambda c: bot.get_chat_member(TOKEN, 1, 2, client=c),
    ],
)
def test_check_methods_error_uses_description_without_token(call):
    def handler(request: httpx.Request) -> httpx.Response:
        body = {"ok": False, "error_code": 401, "description": f"Unauthorized {TOKEN}"}
        return httpx.Response(401, json=body)

    with pytest.raises(BotError, match="Unauthorized") as info:
        call(_client(handler))

    assert TOKEN not in str(info.value)


@pytest.mark.parametrize(
    "call",
    [
        lambda c: bot.get_me(TOKEN, client=c),
        lambda c: bot.get_chat(TOKEN, 1, client=c),
        lambda c: bot.get_chat_member(TOKEN, 1, 2, client=c),
    ],
)
def test_check_methods_network_error_hides_token(call):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot connect to {request.url}")

    with pytest.raises(BotError, match="ConnectError") as info:
        call(_client(handler))

    assert TOKEN not in str(info.value)
    assert info.value.__cause__ is None


def test_empty_token_raises_without_request():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request expected without a token")

    with pytest.raises(BotError):
        bot.get_me("", client=_client(handler))


def test_non_object_result_is_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "result": True})

    with pytest.raises(BotError, match="результат"):
        bot.get_me(TOKEN, client=_client(handler))


def _fake_api(member=None, chat_error=None, me_error=None):
    calls = []

    def get_me(token):
        calls.append(("get_me", token))
        if me_error:
            raise BotError(me_error)
        return {"id": 9, "username": "my_bot"}

    def get_chat(token, chat_id):
        calls.append(("get_chat", token, chat_id))
        if chat_error:
            raise BotError(chat_error)
        return {"id": chat_id, "title": "T"}

    def get_chat_member(token, chat_id, user_id):
        calls.append(("get_chat_member", token, chat_id, user_id))
        return member

    api = SimpleNamespace(get_me=get_me, get_chat=get_chat, get_chat_member=get_chat_member)
    return api, calls


def test_check_publish_target_creator():
    api, calls = _fake_api(member={"status": "creator"})

    verdict = bot.check_publish_target(TOKEN, "-100500", api=api)

    assert verdict.startswith("ок:")
    assert calls[-1] == ("get_chat_member", TOKEN, "-100500", 9)


def test_check_publish_target_admin_can_post():
    api, _ = _fake_api(member={"status": "administrator", "can_post_messages": True})

    assert bot.check_publish_target(TOKEN, "-100500", api=api) == (
        "ок: бот — администратор, может публиковать"
    )


def test_check_publish_target_admin_in_group_without_field():
    api, _ = _fake_api(member={"status": "administrator"})

    assert bot.check_publish_target(TOKEN, "-100500", api=api).startswith("ок:")


def test_check_publish_target_admin_cannot_post():
    api, _ = _fake_api(member={"status": "administrator", "can_post_messages": False})

    verdict = bot.check_publish_target(TOKEN, "-100500", api=api)

    assert not verdict.startswith("ок:")
    assert "без права публикации" in verdict


def test_check_publish_target_plain_member():
    api, _ = _fake_api(member={"status": "member"})

    verdict = bot.check_publish_target(TOKEN, "-100500", api=api)

    assert not verdict.startswith("ок:")
    assert "не администратор" in verdict


def test_check_publish_target_left_or_kicked():
    api, _ = _fake_api(member={"status": "left"})

    verdict = bot.check_publish_target(TOKEN, "-100500", api=api)

    assert "не состоит" in verdict
    assert "left" in verdict


def test_check_publish_target_chat_not_found():
    api, calls = _fake_api(chat_error="Bot API: Bad Request: chat not found")

    verdict = bot.check_publish_target(TOKEN, "-100500", api=api)

    assert verdict.startswith("чат не найден")
    assert all(call[0] != "get_chat_member" for call in calls)


def test_check_publish_target_bad_token():
    api, _ = _fake_api(me_error="Bot API: Unauthorized")

    verdict = bot.check_publish_target("bad", "-100500", api=api)

    assert verdict == "ошибка проверки: Bot API: Unauthorized"


def test_check_publish_target_with_mock_transport_never_leaks_token(monkeypatch):
    # The default api is the module itself: run the whole chain over a mock transport.
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/getMe"):
            return httpx.Response(200, json={"ok": True, "result": {"id": 9}})
        if request.url.path.endswith("/getChat"):
            return httpx.Response(200, json={"ok": True, "result": {"id": 1}})
        raise httpx.ConnectError(f"cannot connect to {request.url}")

    real = httpx.Client
    monkeypatch.setattr(
        bot.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler))
    )

    verdict = bot.check_publish_target(TOKEN, "-100500")

    assert "ConnectError" in verdict
    assert TOKEN not in verdict


class _ListHandler(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record):
        self.lines.append(record.getMessage())


def test_httpx_logs_token_at_info_by_default(caplog):
    # Baseline: without the fix, httpx logs the full URL (with the token) at INFO.
    caplog.set_level(logging.INFO)

    send_message("-100500", "x", token=TOKEN, client=_client(_ok()))

    assert TOKEN in caplog.text


def test_worker_configure_logging_keeps_token_out_of_logs(restore_logging):
    from worker.main import configure_logging

    configure_logging()
    handler = _ListHandler()
    logging.getLogger().addHandler(handler)

    send_message("-100500", "x", token=TOKEN, client=_client(_ok()))

    assert TOKEN not in "\n".join(handler.lines)
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING
