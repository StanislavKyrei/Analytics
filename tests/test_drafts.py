import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from core.bot import BotError
from core.db.models import (
    Channel,
    Digest,
    Draft,
    Extraction,
    Post,
    Prompt,
    PromptSnapshot,
    TgBot,
)
from core.drafts import (
    MAX_POSTS,
    MAX_TEXT,
    DraftFailed,
    DraftStateError,
    PublishError,
    StoryNotFound,
    approve,
    collect_draft_input,
    create_draft,
    generate_draft_text,
    parse_text,
    publish,
    resolve_publishing,
    update_text,
)
from core.llm_gateway import BudgetExceeded, LLMBadResponse, LLMResult
from core.llm_gateway.stats import estimate_cost
from core.prompts import DEFAULT_PROMPTS_DIR, list_versions, sync_prompt_files
from core.telegram_setup import create_bot, create_target

NOW = datetime(2026, 11, 2, 8, 0, tzinfo=UTC)
_counter = {"n": 0}


class FakeLLM:
    """Returns scripted answers (dict, or an exception to raise) one per call."""

    def __init__(self, *script, cost=0.003):
        self.script = list(script)
        self.cost = cost
        self.calls: list[dict] = []

    def __call__(self, session, **kwargs):
        self.calls.append(kwargs)
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return LLMResult(text="", data=item, cost_usd=self.cost, model="fake")


@pytest.fixture
def ready(db):
    if db.scalar(select(Prompt).where(Prompt.kind == "draft", Prompt.is_active)) is None:
        db.add(Prompt(kind="draft", version=9001, text="ПРОМПТ ЧЕРНОВИКА", is_active=True))
    if db.get(PromptSnapshot, "draft-test") is None:
        db.add(PromptSnapshot(hash="draft-test", text="p"))
    db.flush()
    return db


def _channel(db, **kwargs):
    _counter["n"] += 1
    channel = Channel(status="active", username=f"drf{_counter['n']}", **kwargs)
    db.add(channel)
    db.flush()
    return channel


def _post(db, channel, claims=None, extracted=True, url="auto"):
    _counter["n"] += 1
    n = _counter["n"]
    post = Post(
        channel_id=channel.id,
        tg_msg_id=n,
        date=NOW - timedelta(hours=n % 20),
        text="text",
        url=f"https://t.me/x/{n}" if url == "auto" else url,
        status="done",
    )
    db.add(post)
    db.flush()
    if extracted:
        db.add(
            Extraction(
                post_id=post.id,
                snapshot_hash="draft-test",
                model="m",
                data={"summary": f"Итог {n}", "claims": claims or []},
                is_current=True,
            )
        )
        db.flush()
    return post


def _digest(db, stories):
    digest = Digest(
        created_at=NOW,
        period_from=NOW - timedelta(hours=12),
        period_to=NOW,
        content={"stories": stories},
        cost_usd=0,
    )
    db.add(digest)
    db.flush()
    return digest


def _story(key, positions, **kwargs):
    return {
        "key": key,
        "title": f"Сюжет {key}",
        "what_happened": "Случилось.",
        "positions": positions,
        "disagreement": None,
        "new_vs_previous": None,
        **kwargs,
    }


def _setup(db):
    channel = _channel(db, title="Канал А", role_main="Аналитик")
    ok = {"id": "c1", "kind": "fact", "text": "Факт", "quote": "дословно", "quote_ok": True}
    bad = {"id": "c2", "kind": "fact", "text": "Не найден", "quote": "нет", "quote_ok": False}
    post = _post(db, channel, claims=[ok, bad])
    digest = _digest(
        db,
        [
            _story(
                "s-one",
                [{"channel_id": channel.id, "post_ids": [post.id], "text": "Пишет так"}],
            )
        ],
    )
    return channel, post, digest


def test_create_draft_saves_draft_with_status_draft(ready):
    _, post, digest = _setup(ready)
    llm = FakeLLM({"text": "  Текст поста  "})

    draft = create_draft(ready, digest, "s-one", llm=llm)

    assert draft.id is not None
    assert draft.status == "draft"
    assert draft.text == "Текст поста"
    assert draft.digest_id == digest.id and draft.story_key == "s-one"
    assert draft.published_msg_id is None
    assert ready.get(Draft, draft.id) is draft
    call = llm.calls[0]
    assert call["purpose"] == "draft" and call["priority"] == "daily"
    assert call["system"] == "ПРОМПТ ЧЕРНОВИКА"
    assert "thinking" not in call  # the thinking mode stays off (gateway default)


def test_generate_draft_text_trial_returns_text_without_saving(ready):
    _, _, digest = _setup(ready)
    trial_prompt = Prompt(kind="draft", version=9002, text="ПРОБНЫЙ ПРОМПТ", is_active=False)
    llm = FakeLLM({"text": "  Пробный текст  "})
    before = ready.scalar(select(func.count()).select_from(Draft))

    text = generate_draft_text(
        ready, digest, "s-one", prompt=trial_prompt, purpose="draft_trial", llm=llm
    )

    assert text == "Пробный текст"
    assert ready.scalar(select(func.count()).select_from(Draft)) == before
    (call,) = llm.calls
    assert call["purpose"] == "draft_trial" and call["priority"] == "daily"
    assert call["system"] == "ПРОБНЫЙ ПРОМПТ"


def test_generate_draft_text_defaults_to_active_prompt(ready):
    _, _, digest = _setup(ready)
    llm = FakeLLM({"text": "Текст"})

    generate_draft_text(ready, digest, "s-one", llm=llm)

    assert llm.calls[0]["purpose"] == "draft" and llm.calls[0]["system"] == "ПРОМПТ ЧЕРНОВИКА"


def test_generate_draft_text_unknown_story_and_bad_answers(ready):
    _, _, digest = _setup(ready)
    with pytest.raises(StoryNotFound):
        generate_draft_text(ready, digest, "nope", llm=FakeLLM())
    with pytest.raises(DraftFailed):
        generate_draft_text(ready, digest, "s-one", llm=FakeLLM({"text": ""}, {"x": 1}))


def test_unknown_story_key_raises_without_call(ready):
    _, _, digest = _setup(ready)
    llm = FakeLLM()

    with pytest.raises(StoryNotFound) as info:
        create_draft(ready, digest, "nope", llm=llm)

    assert isinstance(info.value, LookupError)
    assert "nope" in str(info.value) and "сюжета" in str(info.value)
    assert llm.calls == []
    assert ready.scalar(select(Draft).where(Draft.digest_id == digest.id)) is None


def test_digest_without_stories_raises(ready):
    digest = _digest(ready, [])
    digest.content = {}
    with pytest.raises(StoryNotFound):
        create_draft(ready, digest, "x", llm=FakeLLM())


def test_input_has_story_positions_quotes_and_links(ready):
    channel, post, digest = _setup(ready)
    other = _channel(ready, title=None, role_main="Инсайдер", role_extra="Новости")
    other_post = _post(ready, other, extracted=False, url=None)
    story = _story(
        "s-two",
        [
            {"channel_id": channel.id, "post_ids": [post.id, post.id], "text": "А"},
            {"channel_id": other.id, "post_ids": [other_post.id, 999999999], "text": "Б"},
        ],
        disagreement="Спорят",
        new_vs_previous="Новое",
    )

    data = collect_draft_input(ready, digest, story)

    assert data["story"] == {
        "key": "s-two",
        "title": "Сюжет s-two",
        "what_happened": "Случилось.",
        "disagreement": "Спорят",
        "new_vs_previous": "Новое",
    }
    assert data["positions"][0] == {
        "channel": "Канал А",
        "role": "Аналитик",
        "text": "А",
        "post_ids": [post.id],
    }
    assert data["positions"][1]["channel"] == other.username  # no title: username
    assert data["positions"][1]["role"] == "Инсайдер, Новости"
    assert data["positions"][1]["post_ids"] == [other_post.id]  # the missing id is dropped
    first, second = data["posts"]
    assert first["id"] == post.id and first["url"] == post.url
    assert first["quotes"] == [{"claim": "Факт", "kind": "fact", "quote": "дословно"}]
    assert first["summary"].startswith("Итог")
    assert second["url"] is None and second["quotes"] == [] and second["summary"] is None


def test_input_is_limited_to_max_posts(ready):
    channel = _channel(ready, title="К")
    posts = [_post(ready, channel) for _ in range(MAX_POSTS + 5)]
    ids = [p.id for p in posts]
    story = _story("many", [{"channel_id": channel.id, "post_ids": ids, "text": "t"}])
    digest = _digest(ready, [story])

    data = collect_draft_input(ready, digest, story)

    assert [p["id"] for p in data["posts"]] == ids[:MAX_POSTS]
    assert data["positions"][0]["post_ids"] == ids[:MAX_POSTS]


def test_user_message_is_json_with_the_input(ready):
    _, post, digest = _setup(ready)
    llm = FakeLLM({"text": "ok"})

    create_draft(ready, digest, "s-one", llm=llm)

    payload = json.loads(llm.calls[0]["user"])
    assert set(payload) == {"story", "positions", "posts"}
    assert payload["posts"][0]["quotes"][0]["quote"] == "дословно"
    assert "Не найден" not in llm.calls[0]["user"]  # a claim without a found quote is not sent


@pytest.mark.parametrize(
    "answer",
    [None, [], {}, {"text": 5}, {"text": ""}, {"text": "   "}, {"text": "я" * (MAX_TEXT + 1)}],
)
def test_bad_answer_is_retried_once_then_ok(ready, answer):
    _, _, digest = _setup(ready)
    llm = FakeLLM(answer, {"text": "Хороший"})

    draft = create_draft(ready, digest, "s-one", llm=llm)

    assert draft.text == "Хороший" and len(llm.calls) == 2


def test_two_bad_answers_raise_and_save_nothing(ready):
    _, _, digest = _setup(ready)
    llm = FakeLLM({"text": "я" * (MAX_TEXT + 1)}, LLMBadResponse("не JSON"))

    with pytest.raises(DraftFailed) as info:
        create_draft(ready, digest, "s-one", llm=llm)

    assert "черновик" in str(info.value)
    assert ready.scalar(select(Draft).where(Draft.digest_id == digest.id)) is None


def test_text_of_exactly_max_length_is_accepted(ready):
    _, _, digest = _setup(ready)
    draft = create_draft(ready, digest, "s-one", llm=FakeLLM({"text": "я" * MAX_TEXT}))
    assert len(draft.text) == MAX_TEXT


def test_gateway_error_propagates_without_retry(ready):
    _, _, digest = _setup(ready)
    llm = FakeLLM(BudgetExceeded("лимит"), {"text": "x"})

    with pytest.raises(BudgetExceeded):
        create_draft(ready, digest, "s-one", llm=llm)

    assert len(llm.calls) == 1
    assert ready.scalar(select(Draft).where(Draft.digest_id == digest.id)) is None


def test_several_drafts_per_story_are_allowed(ready):
    _, _, digest = _setup(ready)
    one = create_draft(ready, digest, "s-one", llm=FakeLLM({"text": "1"}))
    two = create_draft(ready, digest, "s-one", llm=FakeLLM({"text": "2"}))
    assert one.id != two.id


def test_parse_text():
    assert parse_text({"text": " a "}, set()) == "a"
    with pytest.raises(ValueError):
        parse_text("a", set())


def test_generate_draft_text_accepts_link_from_input(ready):
    _, post, digest = _setup(ready)
    llm = FakeLLM({"text": f"Подробнее: {post.url}."})

    text = generate_draft_text(ready, digest, "s-one", llm=llm)

    assert text == f"Подробнее: {post.url}."
    assert len(llm.calls) == 1


def test_generate_draft_text_accepts_tme_link_without_scheme(ready):
    _, post, digest = _setup(ready)
    bare = post.url.removeprefix("https://")
    llm = FakeLLM({"text": f"Источник ({bare})"})

    text = generate_draft_text(ready, digest, "s-one", llm=llm)

    assert bare in text
    assert len(llm.calls) == 1


def test_generate_draft_text_foreign_link_twice_fails(ready):
    _, _, digest = _setup(ready)
    llm = FakeLLM(
        {"text": "Смотри https://evil.example/x"}, {"text": "Или evil: https://evil.example"}
    )

    with pytest.raises(DraftFailed) as info:
        generate_draft_text(ready, digest, "s-one", llm=llm)

    assert "ссылка не из постов сюжета" in str(info.value)
    assert len(llm.calls) == 2


def test_generate_draft_text_foreign_link_then_good_text_retries(ready):
    _, post, digest = _setup(ready)
    llm = FakeLLM({"text": "https://evil.example"}, {"text": f"Ок {post.url}"})

    assert generate_draft_text(ready, digest, "s-one", llm=llm) == f"Ок {post.url}"
    assert len(llm.calls) == 2


def test_generate_draft_text_foreign_tme_link_fails(ready):
    _, post, digest = _setup(ready)
    other = "t.me/other/99"
    llm = FakeLLM({"text": f"См. {other}"}, {"text": f"И {post.url}, и {other}"})

    with pytest.raises(DraftFailed):
        generate_draft_text(ready, digest, "s-one", llm=llm)


def test_parse_text_links_rules():
    allowed = {"https://t.me/x/1"}
    # trailing punctuation does not matter
    for tail in ".,;:!?)»\"'":
        assert parse_text({"text": f"См. https://t.me/x/1{tail}"}, allowed)
    assert parse_text({"text": "(t.me/x/1)."}, allowed)
    assert parse_text({"text": "без ссылок, версия 1.5 и т.д."}, allowed)
    with pytest.raises(ValueError, match="ссылка не из постов сюжета: https://evil.example"):
        parse_text({"text": "Тут https://evil.example."}, allowed)
    with pytest.raises(ValueError):
        parse_text({"text": "http://t.me/x/1"}, allowed)
    with pytest.raises(ValueError):
        parse_text({"text": "t.me/x/2"}, allowed)
    with pytest.raises(ValueError):
        parse_text({"text": "https://t.me/x/1"}, set())


def test_real_draft_prompt_is_loaded_and_has_the_contract(db):
    inserted = sync_prompt_files(db, DEFAULT_PROMPTS_DIR)

    assert ("draft", 1) in inserted
    prompt = next(p for p in list_versions(db, "draft") if p.version == 1)
    text = prompt.text
    assert "только JSON" in text and '{"text": "' in text
    assert "4000" in text and "(заполнить в админке)" in text and "Как я пишу" in text
    for name in ("story", "positions", "posts", "quotes", "url"):
        assert name in text


def test_estimate_cost_for_draft_works(db):
    assert estimate_cost(db, "draft", 1) > 0


# --- statuses and publishing (P2.11.3) ---


class FakeSend:
    """Records calls; returns a message id or raises the given exception."""

    def __init__(self, result=555):
        self.result = result
        self.calls: list[tuple] = []

    def __call__(self, chat_id, text, *, token):
        self.calls.append((chat_id, text, token))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _target(db, chat_id="@my_channel", token="111:token-a", title="Канал"):
    bot = create_bot(db, title=f"Бот {title}", token=token, username=None)
    return create_target(db, kind="publish", chat_id=chat_id, title=title, bot_id=bot.id)


def _draft(db, status="draft", text="Текст поста"):
    digest = _digest(db, [_story("s-one", [])])
    draft = Draft(digest_id=digest.id, story_key="s-one", text=text, status=status)
    db.add(draft)
    db.flush()
    return draft


def test_update_text_strips_and_keeps_draft_status(db):
    draft = _draft(db)

    update_text(db, draft, "  Новый текст  ")

    assert draft.text == "Новый текст" and draft.status == "draft"


def test_update_text_of_approved_returns_to_draft(db):
    draft = _draft(db, "approved")

    update_text(db, draft, "Правка")

    assert draft.text == "Правка" and draft.status == "draft"


def test_update_text_of_published_is_forbidden(db):
    draft = _draft(db, "published")

    with pytest.raises(DraftStateError, match="Опубликованный"):
        update_text(db, draft, "Правка")

    assert draft.text == "Текст поста" and draft.status == "published"


@pytest.mark.parametrize("bad", ["", "   \n", "я" * (MAX_TEXT + 1)])
def test_update_text_rejects_empty_and_too_long(db, bad):
    draft = _draft(db)

    with pytest.raises(ValueError):
        update_text(db, draft, bad)

    assert draft.text == "Текст поста"


def test_update_text_accepts_max_length(db):
    draft = _draft(db)
    update_text(db, draft, "я" * MAX_TEXT)
    assert len(draft.text) == MAX_TEXT


def test_approve_moves_draft_to_approved(db):
    draft = _draft(db)

    approve(db, draft)

    assert draft.status == "approved"


@pytest.mark.parametrize("status", ["approved", "published"])
def test_approve_only_from_draft(db, status):
    draft = _draft(db, status)

    with pytest.raises(DraftStateError):
        approve(db, draft)

    assert draft.status == status


def test_approve_rejects_empty_text(db):
    draft = _draft(db, text="   ")

    with pytest.raises(DraftStateError, match="Пустой"):
        approve(db, draft)

    assert draft.status == "draft"


def test_publish_sends_and_marks_published(db):
    draft = _draft(db, "approved")
    send = FakeSend(555)

    target = _target(db)

    result = publish(db, draft, target, send)

    assert send.calls == [("@my_channel", "Текст поста", "111:token-a")]
    assert result is draft
    assert draft.status == "published" and draft.published_msg_id == 555
    db.expire(draft)
    assert draft.status == "published" and draft.published_msg_id == 555
    assert draft.target_id == target.id


def test_publish_uses_token_of_the_bot_of_the_target(db):
    first = _target(db, chat_id="-100111", token="111:token-a", title="Первый")
    second = _target(db, chat_id="-100222", token="222:token-b", title="Второй")
    draft = _draft(db, "approved")
    send = FakeSend()

    publish(db, draft, second, send)

    assert send.calls == [("-100222", "Текст поста", "222:token-b")]
    assert draft.target_id == second.id != first.id


def test_publish_without_target_fails_before_sending(db):
    draft = _draft(db, "approved")
    send = FakeSend()

    with pytest.raises(PublishError) as info:
        publish(db, draft, None, send)

    assert str(info.value) == ("Не задан канал публикации — добавьте его в разделе «Разработчик»")
    assert send.calls == []
    assert draft.status == "approved" and draft.published_msg_id is None
    assert draft.target_id is None


def test_publish_unreadable_bot_token_is_publish_error(db):
    target = _target(db)
    db.get(TgBot, target.bot_id).token_enc = "not-a-fernet-token"
    db.flush()
    draft = _draft(db, "approved")
    send = FakeSend()

    with pytest.raises(PublishError, match="Токен бота не читается"):
        publish(db, draft, target, send)

    assert send.calls == []
    assert draft.status == "approved" and draft.target_id is None


def test_publish_forbidden_without_approval(db):
    draft = _draft(db)
    send = FakeSend()

    with pytest.raises(DraftStateError, match="не одобрен"):
        publish(db, draft, _target(db), send)

    assert send.calls == []
    assert draft.status == "draft" and draft.published_msg_id is None


def test_publish_twice_is_forbidden(db):
    draft = _draft(db, "approved")
    send = FakeSend(10)
    target = _target(db)
    publish(db, draft, target, send)

    with pytest.raises(DraftStateError, match="уже опубликован"):
        publish(db, draft, target, send)

    assert len(send.calls) == 1
    assert draft.published_msg_id == 10


def test_publish_rechecks_status_in_database(db):
    # The object in memory is stale (still approved) while the row was published elsewhere.
    draft = _draft(db, "approved")
    db.execute(
        Draft.__table__.update()
        .where(Draft.id == draft.id)
        .values(status="published", published_msg_id=1)
    )
    assert draft.status == "approved"
    send = FakeSend()

    with pytest.raises(DraftStateError, match="уже опубликован"):
        publish(db, draft, _target(db), send)

    assert send.calls == []


def test_publish_bot_error_keeps_status_approved(db):
    draft = _draft(db, "approved")
    send = FakeSend(BotError("Bot API: chat not found"))
    target = _target(db)

    with pytest.raises(PublishError, match="chat not found"):
        publish(db, draft, target, send)

    assert draft.status == "approved" and draft.published_msg_id is None
    assert draft.target_id is None
    # The draft can be published again after the failure.
    send.result = 99
    publish(db, draft, target, send)
    assert draft.status == "published" and draft.published_msg_id == 99
    assert draft.target_id == target.id


def test_full_flow_draft_edit_approve_publish(db):
    draft = _draft(db)
    approve(db, draft)
    update_text(db, draft, "Правка после одобрения")
    assert draft.status == "draft"
    approve(db, draft)

    publish(db, draft, _target(db), FakeSend(5))

    assert draft.status == "published" and draft.text == "Правка после одобрения"


def test_publish_writes_publishing_before_sending(db):
    draft = _draft(db, "approved")
    seen = []

    def send(chat_id, text, *, token):
        seen.append(db.scalar(select(Draft.status).where(Draft.id == draft.id)))
        return 5

    publish(db, draft, _target(db), send)

    assert seen == ["publishing"]
    assert draft.status == "published"


def test_publish_commits_publishing_before_sending(db, monkeypatch):
    draft = _draft(db, "approved")
    target = _target(db)
    commits = []
    real_commit = db.commit

    def commit():
        commits.append(draft.status)
        real_commit()

    monkeypatch.setattr(db, "commit", commit)
    send = FakeSend(8)

    publish(db, draft, target, send)

    # One commit before the send (status publishing); the final one is the caller's.
    assert commits == ["publishing"]
    assert len(send.calls) == 1


def test_publish_bot_error_returns_to_approved_in_database(db):
    draft = _draft(db, "approved")

    with pytest.raises(PublishError):
        publish(db, draft, _target(db), FakeSend(BotError("Bot API: boom")))

    db.rollback()  # whatever the caller does next, the committed state is `approved`
    db.expire_all()
    assert db.get(Draft, draft.id).status == "approved"


def test_publish_lost_commit_after_send_leaves_publishing_and_blocks_resend(db):
    draft = _draft(db, "approved")
    target = _target(db)
    send = FakeSend(31)
    publish(db, draft, target, send)
    assert draft.status == "published"

    # The caller's commit failed: the changes after the first commit are rolled back.
    db.rollback()
    db.expire_all()
    stored = db.get(Draft, draft.id)
    assert stored.status == "publishing" and stored.published_msg_id is None

    with pytest.raises(DraftStateError, match="проверьте канал"):
        publish(db, stored, target, send)
    assert len(send.calls) == 1
    assert db.get(Draft, draft.id).status == "publishing"


def test_update_text_of_publishing_is_forbidden(db):
    draft = _draft(db, "publishing")

    with pytest.raises(DraftStateError):
        update_text(db, draft, "Правка")

    assert draft.text == "Текст поста" and draft.status == "publishing"


def test_approve_of_publishing_is_forbidden(db):
    draft = _draft(db, "publishing")

    with pytest.raises(DraftStateError):
        approve(db, draft)

    assert draft.status == "publishing"


def test_resolve_publishing_published(db):
    draft = _draft(db, "publishing")

    resolve_publishing(db, draft, True)

    assert draft.status == "published" and draft.published_msg_id is None


def test_resolve_publishing_back_to_approved(db):
    draft = _draft(db, "publishing")

    resolve_publishing(db, draft, False)

    assert draft.status == "approved" and draft.published_msg_id is None
    # Publishing is possible again.
    publish(db, draft, _target(db), FakeSend(2))
    assert draft.status == "published"


@pytest.mark.parametrize("status", ["draft", "approved", "published"])
@pytest.mark.parametrize("published", [True, False])
def test_resolve_publishing_only_from_publishing(db, status, published):
    draft = _draft(db, status)

    with pytest.raises(DraftStateError):
        resolve_publishing(db, draft, published)

    assert draft.status == status


def test_resolve_publishing_rechecks_status_in_database(db):
    draft = _draft(db, "publishing")
    db.execute(Draft.__table__.update().where(Draft.id == draft.id).values(status="approved"))
    assert draft.status == "publishing"

    with pytest.raises(DraftStateError):
        resolve_publishing(db, draft, True)
