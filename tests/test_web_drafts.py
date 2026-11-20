"""Admin "Редакция": make a draft from a story, edit, approve, publish (bot is a fake)."""

import pytest
from sqlalchemy import func, select

from core.bot import BotError
from core.db.models import Draft, LlmUsage, Prompt
from core.drafts import MAX_TEXT
from core.llm_gateway import BudgetExceeded, LLMError, PeakHoursDeferred
from core.telegram_setup import create_bot, create_target
from tests.test_web_digests import (
    FakeLLM,
    client,  # noqa: F401  (fixture)
    make_channel,
    make_digest,
    make_post,
    story,
    use_llm,
)
from web.app import app
from web.deps import get_sender


class FakeSender:
    def __init__(self, result=777, error=None):
        self.result = result
        self.error = error
        self.calls: list[tuple] = []

    def __call__(self, chat_id, text, *, token):
        self.calls.append((chat_id, text, token))
        if self.error:
            raise self.error
        return self.result


def use_sender(sender) -> None:
    app.dependency_overrides[get_sender] = lambda: sender


def configure_chat(db, chat_id="-1001", token="111:web-token"):
    """A default publishing channel (target of a bot) in the database."""
    bot = create_bot(db, title="Бот", token=token, username=None)
    target = create_target(db, kind="publish", chat_id=chat_id, title="Канал", bot_id=bot.id)
    db.commit()  # the routes roll back on errors: keep the setup
    return target


@pytest.fixture
def ready(db):
    if db.scalar(select(Prompt).where(Prompt.kind == "draft", Prompt.is_active)) is None:
        db.add(Prompt(kind="draft", version=9001, text="ПРОМПТ ЧЕРНОВИКА", is_active=True))
        db.flush()
    return db


@pytest.fixture
def digest(ready):
    channel = make_channel(ready, 1)
    post = make_post(ready, channel, 11)
    result = make_digest(
        ready,
        [
            story(
                "oil",
                [{"channel_id": channel.id, "post_ids": [post.id], "text": "Нефть дорожает"}],
            )
        ],
    )
    ready.commit()
    return result


def make_draft(db, digest, status="draft", text="Текст поста", **kw) -> Draft:
    draft = Draft(digest_id=digest.id, story_key="oil", text=text, status=status, **kw)
    db.add(draft)
    db.flush()
    db.commit()  # the routes roll back on errors: keep the setup
    return draft


HX = {"HX-Request": "true"}


# --- digest page button and menu ---


def test_digest_page_has_draft_button_with_estimate(client, digest):  # noqa: F811
    text = client.get(f"/digests/{digest.id}").text
    assert f'hx-post="/digests/{digest.id}/stories/oil/draft"' in text
    assert "Черновик поста (≈ $" in text


def test_menu_has_editorial(client):  # noqa: F811
    response = client.get("/drafts")
    assert response.status_code == 200
    assert 'href="/drafts"' in response.text and "Редакция" in response.text
    assert "Черновиков пока нет" in response.text


# --- creation ---


def test_create_from_story(client, db, digest):  # noqa: F811
    llm = FakeLLM({"text": "Готовый пост про нефть"})
    use_llm(llm)

    response = client.post(f"/digests/{digest.id}/stories/oil/draft")

    assert response.status_code == 303
    draft = db.scalars(select(Draft)).one()
    assert response.headers["location"] == f"/drafts/{draft.id}"
    assert (draft.digest_id, draft.story_key, draft.status) == (digest.id, "oil", "draft")
    assert draft.text == "Готовый пост про нефть"
    assert len(llm.calls) == 1 and llm.calls[0]["purpose"] == "draft"


def test_create_htmx_redirect(client, db, digest):  # noqa: F811
    use_llm(FakeLLM({"text": "Пост"}))
    response = client.post(f"/digests/{digest.id}/stories/oil/draft", headers=HX)
    draft = db.scalars(select(Draft)).one()
    assert response.status_code == 200
    assert response.headers["HX-Redirect"] == f"/drafts/{draft.id}"


@pytest.mark.parametrize(
    ("error", "text"),
    [
        (BudgetExceeded("x"), "лимит"),
        (PeakHoursDeferred("x"), "часы пик"),
        (LLMError("сбой"), "Ошибка обращения к LLM: сбой"),
    ],
)
def test_create_llm_errors_are_400(client, db, digest, error, text):  # noqa: F811
    use_llm(FakeLLM(error))
    response = client.post(f"/digests/{digest.id}/stories/oil/draft")
    assert response.status_code == 400
    assert text in response.text
    assert db.scalar(select(func.count()).select_from(Draft)) == 0


def test_create_unusable_answer_is_400(client, db, digest):  # noqa: F811
    use_llm(FakeLLM({"text": ""}, {"nope": 1}))
    response = client.post(f"/digests/{digest.id}/stories/oil/draft")
    assert response.status_code == 400
    assert "Не удалось получить черновик" in response.text
    assert db.scalar(select(func.count()).select_from(Draft)) == 0


def test_create_unknown_story_and_digest(client, digest):  # noqa: F811
    llm = FakeLLM()
    use_llm(llm)
    response = client.post(f"/digests/{digest.id}/stories/nope/draft")
    assert response.status_code == 400 and "нет сюжета" in response.text
    assert client.post("/digests/999999/stories/oil/draft").status_code == 404
    assert llm.calls == []


# --- list and editor ---


def test_list_shows_status_title_and_links(client, db, digest):  # noqa: F811
    d1 = make_draft(db, digest)
    make_draft(db, digest, status="approved")
    d3 = make_draft(db, digest, status="published", published_msg_id=5)
    d3.story_key = "gone"
    db.flush()

    text = client.get("/drafts").text

    assert "черновик" in text and "одобрен" in text and "опубликован" in text
    assert "Сюжет oil" in text  # title from the digest
    assert "gone" in text  # key when the story is not found
    assert f'href="/drafts/{d1.id}"' in text and f'href="/digests/{digest.id}"' in text


def test_editor_shows_text_and_actions(client, db, digest):  # noqa: F811
    draft = make_draft(db, digest, text="Строка 1\n<b>строка 2</b>")
    text = client.get(f"/drafts/{draft.id}").text
    assert "Строка 1" in text and "&lt;b&gt;строка 2&lt;/b&gt;" in text
    assert "<b>строка 2</b>" not in text
    assert 'hx-confirm="Опубликовать в канал?"' in text
    assert "Сначала одобрите черновик" in text  # publish disabled for a draft


def test_editor_unknown_is_404(client):  # noqa: F811
    assert client.get("/drafts/999999").status_code == 404
    assert client.post("/drafts/999999/save", data={"text": "x"}).status_code == 404
    assert client.post("/drafts/999999/approve").status_code == 404
    assert client.post("/drafts/999999/publish").status_code == 404
    assert client.post("/drafts/999999/preview", data={"text": "x"}).status_code == 404


def test_publish_button_needs_chat_id(client, db, digest):  # noqa: F811
    draft = make_draft(db, digest, status="approved")
    assert "Добавьте канал публикации в разделе «Разработчик»" in (
        client.get(f"/drafts/{draft.id}").text
    )
    configure_chat(db)
    text = client.get(f"/drafts/{draft.id}").text
    assert "Добавьте канал публикации" not in text
    assert "Сначала одобрите" not in text


def test_preview_escapes_text_and_counts(client, db, digest):  # noqa: F811
    draft = make_draft(db, digest)
    response = client.post(
        f"/drafts/{draft.id}/preview", data={"text": "<script>alert(1)</script>\nвторая"}
    )
    assert response.status_code == 200
    assert "<script>" not in response.text
    assert "&lt;script&gt;" in response.text and "вторая" in response.text
    assert f"из {MAX_TEXT}" in response.text
    assert "слишком длинный" not in response.text

    long = client.post(f"/drafts/{draft.id}/preview", data={"text": "а" * (MAX_TEXT + 1)})
    assert "слишком длинный" in long.text
    db.refresh(draft)
    assert draft.text == "Текст поста"  # preview saves nothing


# --- edit, approve ---


def test_save_edit(client, db, digest):  # noqa: F811
    draft = make_draft(db, digest)
    response = client.post(f"/drafts/{draft.id}/save", data={"text": "  Новый текст  "})
    assert response.status_code == 303
    assert response.headers["location"] == f"/drafts/{draft.id}?notice=saved"
    db.refresh(draft)
    assert (draft.text, draft.status) == ("Новый текст", "draft")


@pytest.mark.parametrize("text", ["", "   ", "а" * (MAX_TEXT + 1)])
def test_save_invalid_is_400(client, db, digest, text):  # noqa: F811
    draft = make_draft(db, digest)
    response = client.post(f"/drafts/{draft.id}/save", data={"text": text})
    assert response.status_code == 400 and "status fail" in response.text
    db.refresh(draft)
    assert draft.text == "Текст поста"


def test_approve_then_edit_returns_to_draft(client, db, digest):  # noqa: F811
    draft = make_draft(db, digest)
    response = client.post(f"/drafts/{draft.id}/approve", headers=HX)
    assert response.status_code == 200
    assert response.headers["HX-Redirect"] == f"/drafts/{draft.id}?notice=approved"
    db.refresh(draft)
    assert draft.status == "approved"
    assert "Черновик одобрен" in client.get(f"/drafts/{draft.id}?notice=approved").text

    response = client.post(f"/drafts/{draft.id}/save", data={"text": "Правка"})
    assert response.headers["location"].endswith("notice=reverted")
    db.refresh(draft)
    assert (draft.text, draft.status) == ("Правка", "draft")
    page = client.get(f"/drafts/{draft.id}?notice=reverted").text
    assert "Одобрение снято" in page
    assert "zzz" not in client.get(f"/drafts/{draft.id}?notice=zzz").text


def test_approve_twice_is_400(client, db, digest):  # noqa: F811
    draft = make_draft(db, digest, status="approved")
    response = client.post(f"/drafts/{draft.id}/approve")
    assert response.status_code == 400 and "уже одобрен" in response.text


# --- publish ---


def test_publish_approved(client, db, digest):  # noqa: F811
    draft = make_draft(db, digest, status="approved", text="Пост к публикации")
    sender = FakeSender(result=4242)
    use_sender(sender)
    target = configure_chat(db)

    response = client.post(f"/drafts/{draft.id}/publish", headers=HX)

    assert response.status_code == 200
    assert response.headers["HX-Redirect"] == f"/drafts/{draft.id}?notice=published"
    assert sender.calls == [("-1001", "Пост к публикации", "111:web-token")]
    db.refresh(draft)
    assert (draft.status, draft.published_msg_id) == ("published", 4242)
    assert draft.target_id == target.id

    page = client.get(f"/drafts/{draft.id}").text
    assert "4242" in page and "<textarea" not in page  # read-only


def add_target(db, chat_id, token, title, kind="publish"):
    bot = create_bot(db, title=f"Бот {title}", token=token, username=None)
    target = create_target(db, kind=kind, chat_id=chat_id, title=title, bot_id=bot.id)
    db.commit()
    return target


def test_publish_to_chosen_non_default_target(client, db, digest):  # noqa: F811
    default = configure_chat(db)
    other = add_target(db, "-1002", "222:other-token", "Второй канал")
    draft = make_draft(db, digest, status="approved", text="Пост")
    sender = FakeSender(result=55)
    use_sender(sender)

    page = client.get(f"/drafts/{draft.id}").text
    assert 'name="target_id"' in page and "Второй канал" in page
    assert f'<option value="{default.id}" selected>' in page

    response = client.post(
        f"/drafts/{draft.id}/publish", data={"target_id": str(other.id)}, headers=HX
    )

    assert response.status_code == 200
    assert sender.calls == [("-1002", "Пост", "222:other-token")]
    db.refresh(draft)
    assert (draft.status, draft.target_id) == ("published", other.id)
    assert "Второй канал" in client.get(f"/drafts/{draft.id}").text
    assert "Второй канал" in client.get("/drafts").text


@pytest.mark.parametrize("kind", ["notify", "missing", "junk"])
def test_publish_wrong_target_is_400(client, db, digest, kind):  # noqa: F811
    configure_chat(db)
    draft = make_draft(db, digest, status="approved")
    sender = FakeSender()
    use_sender(sender)
    if kind == "notify":
        value = str(add_target(db, "-1003", "333:notify", "Уведомления", kind="notify").id)
    else:
        value = "999999" if kind == "missing" else "abc"

    response = client.post(f"/drafts/{draft.id}/publish", data={"target_id": value})

    assert response.status_code == 400 and "Канал публикации не найден" in response.text
    assert sender.calls == []
    db.refresh(draft)
    assert draft.status == "approved"


def test_no_select_without_publish_targets(client, db, digest):  # noqa: F811
    add_target(db, "-1003", "333:notify", "Уведомления", kind="notify")  # not a publish target
    draft = make_draft(db, digest, status="approved")
    page = client.get(f"/drafts/{draft.id}").text
    assert 'name="target_id"' not in page
    assert "Добавьте канал публикации в разделе «Разработчик»" in page


def test_list_and_page_caption_of_deleted_target(client, db, digest):  # noqa: F811
    draft = make_draft(db, digest, status="published", published_msg_id=7)
    assert "канал удалён" in client.get("/drafts").text
    assert "канал удалён" in client.get(f"/drafts/{draft.id}").text
    target = configure_chat(db)
    draft.target_id = target.id
    db.commit()
    assert "канал удалён" not in client.get("/drafts").text
    assert "«Канал»" in client.get(f"/drafts/{draft.id}").text


@pytest.mark.parametrize("status", ["draft", "published"])
def test_publish_requires_approved(client, db, digest, status):  # noqa: F811
    draft = make_draft(
        db, digest, status=status, published_msg_id=1 if status == "published" else None
    )
    sender = FakeSender()
    use_sender(sender)
    configure_chat(db)

    response = client.post(f"/drafts/{draft.id}/publish")

    assert response.status_code == 400 and "status fail" in response.text
    assert sender.calls == []
    db.refresh(draft)
    assert draft.status == status


def test_publish_without_target_is_400(client, db, digest):  # noqa: F811
    draft = make_draft(db, digest, status="approved")
    sender = FakeSender()
    use_sender(sender)

    response = client.post(f"/drafts/{draft.id}/publish")

    assert response.status_code == 400
    assert "Не задан канал публикации" in response.text and "Разработчик" in response.text
    assert sender.calls == []
    db.refresh(draft)
    assert draft.status == "approved"


def test_publish_bot_error_keeps_approved(client, db, digest):  # noqa: F811
    draft = make_draft(db, digest, status="approved")
    use_sender(FakeSender(error=BotError("Bot API: chat not found")))
    configure_chat(db)

    response = client.post(f"/drafts/{draft.id}/publish")

    assert response.status_code == 400
    assert "Не удалось опубликовать" in response.text and "chat not found" in response.text
    db.refresh(draft)
    assert (draft.status, draft.published_msg_id) == ("approved", None)


def test_no_llm_usage_for_non_llm_actions(client, db, digest):  # noqa: F811
    draft = make_draft(db, digest)
    client.post(f"/drafts/{draft.id}/save", data={"text": "x"})
    client.post(f"/drafts/{draft.id}/approve")
    assert db.scalar(select(func.count()).select_from(LlmUsage)) == 0


@pytest.mark.parametrize("page", ["0", "-1", "10001", str(10**20)])
def test_list_page_out_of_range_is_422(client, page):  # noqa: F811
    assert client.get("/drafts", params={"page": page}).status_code == 422


# --- publishing: the status written before the send and the two ways out ---


def test_publish_sees_publishing_status_during_send(client, db, digest):  # noqa: F811
    draft = make_draft(db, digest, status="approved")
    configure_chat(db)
    seen = []

    def sender(chat_id, text, *, token):
        seen.append(db.scalar(select(Draft.status).where(Draft.id == draft.id)))
        return 12

    use_sender(sender)

    assert client.post(f"/drafts/{draft.id}/publish").status_code == 303
    assert seen == ["publishing"]
    db.refresh(draft)
    assert (draft.status, draft.published_msg_id) == ("published", 12)


def test_publish_of_publishing_is_400_without_send(client, db, digest):  # noqa: F811
    draft = make_draft(db, digest, status="publishing")
    sender = FakeSender()
    use_sender(sender)
    configure_chat(db)

    response = client.post(f"/drafts/{draft.id}/publish")

    assert response.status_code == 400 and "проверьте канал" in response.text
    assert sender.calls == []
    db.refresh(draft)
    assert draft.status == "publishing"


def test_publishing_page_has_warning_and_two_buttons(client, db, digest):  # noqa: F811
    draft = make_draft(db, digest, status="publishing", text="Висящий пост")
    configure_chat(db)

    page = client.get(f"/drafts/{draft.id}").text

    assert "Статус публикации неизвестен: проверьте канал" in page
    assert f'action="/drafts/{draft.id}/mark-published"' in page
    assert f'action="/drafts/{draft.id}/back-to-approved"' in page
    assert page.count("hx-confirm=") == 2
    assert "Отметить опубликованным" in page and "Вернуть в одобренные" in page
    assert "Висящий пост" in page
    assert "<textarea" not in page and f"/drafts/{draft.id}/publish" not in page
    assert f"/drafts/{draft.id}/save" not in page


@pytest.mark.parametrize("status", ["draft", "approved", "published"])
def test_resolve_buttons_only_for_publishing(client, db, digest, status):  # noqa: F811
    draft = make_draft(
        db, digest, status=status, published_msg_id=1 if status == "published" else None
    )
    configure_chat(db)

    page = client.get(f"/drafts/{draft.id}").text

    assert "mark-published" not in page and "back-to-approved" not in page
    assert "Статус публикации неизвестен" not in page


def test_mark_published_moves_publishing_to_published(client, db, digest):  # noqa: F811
    draft = make_draft(db, digest, status="publishing")
    sender = FakeSender()
    use_sender(sender)

    response = client.post(f"/drafts/{draft.id}/mark-published", headers=HX)

    assert response.status_code == 200
    assert response.headers["HX-Redirect"] == f"/drafts/{draft.id}?notice=marked_published"
    db.refresh(draft)
    assert (draft.status, draft.published_msg_id) == ("published", None)
    assert sender.calls == []
    page = client.get(f"/drafts/{draft.id}?notice=marked_published").text
    assert "отмечен опубликованным" in page


def test_back_to_approved_moves_publishing_to_approved(client, db, digest):  # noqa: F811
    draft = make_draft(db, digest, status="publishing")
    sender = FakeSender()
    use_sender(sender)

    response = client.post(f"/drafts/{draft.id}/back-to-approved")

    assert response.status_code == 303
    assert response.headers["location"] == f"/drafts/{draft.id}?notice=returned"
    db.refresh(draft)
    assert draft.status == "approved"
    assert sender.calls == []


@pytest.mark.parametrize("action", ["mark-published", "back-to-approved"])
@pytest.mark.parametrize("status", ["draft", "approved", "published"])
def test_resolve_posts_are_400_outside_publishing(client, db, digest, action, status):  # noqa: F811
    draft = make_draft(
        db, digest, status=status, published_msg_id=1 if status == "published" else None
    )

    response = client.post(f"/drafts/{draft.id}/{action}")

    assert response.status_code == 400 and "status fail" in response.text
    db.refresh(draft)
    assert draft.status == status


@pytest.mark.parametrize("action", ["mark-published", "back-to-approved"])
def test_resolve_unknown_draft_is_404(client, action):  # noqa: F811
    assert client.post(f"/drafts/999999/{action}").status_code == 404


def test_save_of_publishing_is_400(client, db, digest):  # noqa: F811
    draft = make_draft(db, digest, status="publishing", text="Старый")

    response = client.post(f"/drafts/{draft.id}/save", data={"text": "Новый"})

    assert response.status_code == 400
    db.refresh(draft)
    assert (draft.status, draft.text) == ("publishing", "Старый")


# --- links of private channels ---

PRIVATE_WARNING = "В тексте ссылки на закрытые каналы — читателям канала они не откроются"


def test_editor_warns_about_private_channel_links(client, db, digest):  # noqa: F811
    draft = make_draft(db, digest, text="Читайте https://t.me/c/1234567/89 и t.me/news/5")
    assert PRIVATE_WARNING in client.get(f"/drafts/{draft.id}").text


def test_editor_has_no_warning_for_public_links(client, db, digest):  # noqa: F811
    draft = make_draft(db, digest, text="Читайте https://t.me/news/5")
    assert PRIVATE_WARNING not in client.get(f"/drafts/{draft.id}").text
