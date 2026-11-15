"""Scoring against the gold standard: pure functions, no database."""

import copy
import json
import re
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from core.db.models import Channel, Extraction, GoldItem, GoldRun, Post, Prompt, PromptSnapshot
from core.extraction.gold import (
    GOLD_MATCH_THRESHOLD,
    add_from_extraction,
    delete_item,
    run_gold,
    score_item,
    score_set,
    update_item,
)
from core.extraction.step import BATCH_SIZE
from core.llm_gateway import BudgetExceeded, LLMRejected, LLMResult
from tests.test_llm_registry import seed_model_id


def _claim(text, quote="", kind="fact", deadline=None):
    claim = {"id": "c", "kind": kind, "text": text, "quote": quote}
    if kind == "forecast":
        claim["forecast"] = {"deadline": deadline}
    return claim


def _post(claims=(), numbers=(), topics=(), skip=False):
    return {
        "post_id": 1,
        "skip": skip,
        "claims": list(claims),
        "numbers": list(numbers),
        "topics": list(topics),
    }


def test_threshold_constant():
    assert GOLD_MATCH_THRESHOLD == 80


def test_missing_post():
    assert score_item(_post(), None) == {"missing": True}


@pytest.mark.parametrize(
    ("e_skip", "a_skip", "ok"), [(True, True, True), (False, False, True), (True, False, False)]
)
def test_skip_ok(e_skip, a_skip, ok):
    result = score_item(_post(skip=e_skip), _post(skip=a_skip))
    assert result["skip_ok"] is ok


def test_skip_on_either_side_leaves_rest_none():
    expected = _post(claims=[_claim("Рынок вырос на пять процентов")], topics=["a"])
    result = score_item(expected, _post(skip=True))
    assert result["skip_ok"] is False
    assert all(v is None for k, v in result.items() if k != "skip_ok")
    result = score_item(_post(skip=True), expected)
    assert all(v is None for k, v in result.items() if k != "skip_ok")
    both = score_item(_post(skip=True), _post(skip=True))
    assert both["skip_ok"] is True and both["claims_precision"] is None


def test_precision_recall():
    expected = _post(
        claims=[_claim("Центробанк поднял ставку до 16 процентов"), _claim("Рубль укрепился")]
    )
    actual = _post(
        claims=[
            _claim("Центробанк поднял ставку до 16 процентов"),
            _claim("Совсем другое утверждение про нефть"),
            _claim("И ещё одно про газ и трубы"),
            _claim("Ещё что-то про уголь и порты"),
        ]
    )
    result = score_item(expected, actual)
    assert result["claims_precision"] == pytest.approx(1 / 4)
    assert result["claims_recall"] == pytest.approx(1 / 2)
    assert result["kind_share"] == 1.0


def test_empty_lists_give_none():
    result = score_item(_post(), _post())
    assert result["claims_precision"] is None
    assert result["claims_recall"] is None
    assert result["kind_share"] is None
    assert result["deadline_share"] is None
    assert result["numbers_precision"] is None
    assert result["numbers_recall"] is None
    assert result["topics_jaccard"] == 1.0
    assert result["forecasts_expected"] == 0 and result["forecasts_actual"] == 0


def test_empty_actual_side_only():
    result = score_item(_post(claims=[_claim("Рубль укрепился")]), _post())
    assert result["claims_precision"] is None
    assert result["claims_recall"] == 0.0
    assert result["kind_share"] is None


def test_pair_by_equal_quote_with_dissimilar_text():
    quote = "ставка повышена до шестнадцати процентов годовых"
    expected = _post(claims=[_claim("Регулятор ужесточил политику", quote=quote)])
    actual = _post(claims=[_claim("Что-то совсем иное по словам", quote=quote.upper())])
    result = score_item(expected, actual)
    assert result["claims_precision"] == 1.0 and result["claims_recall"] == 1.0


def test_empty_quotes_do_not_pair():
    expected = _post(claims=[_claim("Регулятор ужесточил политику")])
    actual = _post(claims=[_claim("Что-то совсем иное по словам")])
    assert score_item(expected, actual)["claims_recall"] == 0.0


def test_best_pairs_first_one_to_one():
    expected = _post(claims=[_claim("Нефть подорожала на пять процентов за неделю")])
    actual = _post(
        claims=[
            _claim("Нефть подорожала на пять процентов за неделю!"),  # worse, listed first
            _claim("Нефть подорожала на пять процентов за неделю"),  # exact
        ]
    )
    result = score_item(expected, actual)
    assert result["claims_recall"] == 1.0
    assert result["claims_precision"] == pytest.approx(1 / 2)


def test_kind_share():
    expected = _post(
        claims=[
            _claim("Нефть подорожала на пять процентов", kind="fact"),
            _claim("Рубль укрепился сильно", kind="opinion"),
        ]
    )
    actual = _post(
        claims=[
            _claim("Нефть подорожала на пять процентов", kind="opinion"),
            _claim("Рубль укрепился сильно", kind="opinion"),
        ]
    )
    assert score_item(expected, actual)["kind_share"] == pytest.approx(1 / 2)


def test_forecast_counts_and_deadline_share():
    expected = _post(
        claims=[
            _claim("Ставку снизят к лету текущего года", kind="forecast", deadline="2026-06-01"),
            _claim("Рубль подешевеет к концу года заметно", kind="forecast", deadline="2026-12-31"),
            _claim("Обычный факт без прогноза", kind="fact"),
        ]
    )
    actual = _post(
        claims=[
            _claim("Ставку снизят к лету текущего года", kind="forecast", deadline="2026-06-01"),
            _claim("Рубль подешевеет к концу года заметно", kind="forecast", deadline=None),
            _claim("Обычный факт без прогноза", kind="forecast", deadline=None),
            _claim("Лишний прогноз про нефть и газ", kind="forecast"),
        ]
    )
    result = score_item(expected, actual)
    assert result["forecasts_expected"] == 2
    assert result["forecasts_actual"] == 4
    assert result["deadline_share"] == pytest.approx(1 / 2)  # fact/forecast pair is not counted


def test_numbers_value_and_unit():
    expected = _post(
        numbers=[
            {"value": 2.5, "unit": "%"},
            {"value": 10, "unit": "млрд руб"},
            {"value": 3, "unit": "шт"},
        ]
    )
    actual = _post(
        numbers=[
            {"value": 2.5, "unit": "%"},
            {"value": 10, "unit": "млн руб"},  # other unit
            {"value": 3.0000000001, "unit": "ШТ"},  # relative difference ~3e-11: equal
        ]
    )
    result = score_item(expected, actual)
    assert result["numbers_recall"] == pytest.approx(2 / 3)
    assert result["numbers_precision"] == pytest.approx(2 / 3)


def test_numbers_value_differs_and_none_value():
    expected = _post(numbers=[{"value": 5, "unit": "%"}, {"value": None, "unit": None}])
    actual = _post(numbers=[{"value": 6, "unit": "%"}, {"value": None, "unit": ""}, {"value": 5}])
    result = score_item(expected, actual)
    assert result["numbers_recall"] == pytest.approx(1 / 2)  # None/None pair, unit "" == None
    assert result["numbers_precision"] == pytest.approx(1 / 3)


def test_numbers_one_to_one():
    expected = _post(numbers=[{"value": 5, "unit": "%"}])
    actual = _post(numbers=[{"value": 5, "unit": "%"}, {"value": 5, "unit": "%"}])
    result = score_item(expected, actual)
    assert result["numbers_recall"] == 1.0
    assert result["numbers_precision"] == pytest.approx(1 / 2)


def test_topics_jaccard():
    result = score_item(_post(topics=["Нефть", "газ"]), _post(topics=["нефть", "уголь"]))
    assert result["topics_jaccard"] == pytest.approx(1 / 3)
    assert score_item(_post(topics=["a"]), _post())["topics_jaccard"] == 0.0


def test_score_item_does_not_mutate_input():
    expected = _post(
        claims=[_claim("Нефть подорожала на пять процентов")], numbers=[{"value": 1, "unit": "%"}]
    )
    actual = copy.deepcopy(expected)
    snapshot = copy.deepcopy((expected, actual))
    score_item(expected, actual)
    assert (expected, actual) == snapshot


def test_score_set():
    full = score_item(
        _post(
            claims=[_claim("Ставку снизят к лету", kind="forecast", deadline="2026-06-01")],
            topics=["a"],
        ),
        _post(
            claims=[_claim("Ставку снизят к лету", kind="forecast", deadline="2026-06-01")],
            topics=["a"],
        ),
    )
    half = score_item(
        _post(
            claims=[_claim("Рубль укрепился сильно"), _claim("Нефть подорожала на пять процентов")],
            topics=["a"],
        ),
        _post(claims=[_claim("Рубль укрепился сильно")], topics=["b"]),
    )
    skipped = score_item(_post(skip=True), _post(skip=False))
    missing = score_item(_post(), None)
    result = score_set([full, half, skipped, missing])
    assert result["items"] == 4
    assert result["missing"] == 1
    assert result["skip_accuracy"] == pytest.approx(2 / 3)
    assert result["claims_precision"] == pytest.approx(1.0)
    assert result["claims_recall"] == pytest.approx(0.75)
    assert result["topics_jaccard"] == pytest.approx(0.5)
    assert result["deadline_share"] == 1.0
    assert result["numbers_precision"] is None
    assert result["forecasts_expected"] == 1 and result["forecasts_actual"] == 1


def test_score_set_empty_and_all_missing():
    for pairs in ([], [{"missing": True}]):
        result = score_set(pairs)
        assert result["skip_accuracy"] is None
        assert result["claims_recall"] is None
        assert result["forecasts_expected"] == 0
    assert score_set([{"missing": True}])["missing"] == 1


# --- storage and run (database) ---

_POST_RE = re.compile(r'\{"id": (\d+), "date"')
_BASE = datetime(2026, 11, 1, tzinfo=UTC)
_CLAIM_TEXT = "Поставки нефти в регионе вырастут на пять процентов"


class GoldLLM:
    """Answers the posts of a call with `_extraction(post_id)`; `omit` posts are left out,
    a call that contains a `reject` post is refused by the API, `error` is raised at once."""

    def __init__(self, omit=(), reject=(), error=None, model_id=None, bad=False):
        self.omit, self.reject, self.error = set(omit), set(reject), error
        self.model_id, self.bad = model_id, bad
        self.calls: list[list[int]] = []

    def __call__(self, session, **kwargs):
        ids = [int(i) for i in _POST_RE.findall(kwargs["user"])]
        self.calls.append(ids)
        if self.error:
            raise self.error
        if self.reject & set(ids):
            raise LLMRejected("refused")
        if self.bad:
            return LLMResult(text="", data={"posts": 5}, cost_usd=0.01, model="fake")
        data = {"posts": [_extraction(i) for i in ids if i not in self.omit]}
        return LLMResult(
            text="", data=data, cost_usd=0.01, model="fake-model", model_id=self.model_id
        )


def _extraction(post_id):
    return {
        "post_id": post_id,
        "skip": False,
        "summary": "итог",
        "claims": [{"id": "c1", "kind": "fact", "text": _CLAIM_TEXT, "quote": ""}],
    }


def _prompt(db):
    prompt = Prompt(kind="extraction", version=9100, text="ПРОМПТ JSON")
    db.add(prompt)
    db.flush()
    return prompt


def _channel(db, tg_id):
    channel = Channel(tg_id=tg_id, username=f"gold{tg_id}", status="active")
    db.add(channel)
    db.flush()
    return channel


def _mkpost(db, channel, n):
    post = Post(
        channel_id=channel.id,
        tg_msg_id=n,
        date=_BASE + timedelta(minutes=n),
        text="Министр сообщил, что поставки нефти в регионе вырастут на пять процентов.",
        status="done",
    )
    db.add(post)
    db.flush()
    return post


def _extract(db, post, data, is_current=True):
    if db.get(PromptSnapshot, "gold-snap") is None:
        db.add(PromptSnapshot(hash="gold-snap", text="p"))
        db.flush()
    row = Extraction(
        post_id=post.id, snapshot_hash="gold-snap", model="m", data=data, is_current=is_current
    )
    db.add(row)
    db.flush()
    return row


def _gold(db, posts):
    for post in posts:
        db.add(GoldItem(post_id=post.id, data=_extraction(post.id)))
    db.flush()


def test_add_from_extraction_copies_without_service_keys(db):
    post = _mkpost(db, _channel(db, 9701), 1)
    data = _extraction(post.id)
    data["claims"][0]["quote_ok"] = True
    data["numbers"] = [{"value": 5, "unit": "%", "quote": "5%", "quote_ok": False}]
    data["events"] = [{"who": "a", "action": "b", "quote_ok": True}]
    data["warnings"] = ["w"]
    data["reused_from"] = 7
    stored = _extract(db, post, data)

    item, created = add_from_extraction(db, post.id)

    assert created is True
    assert item.post_id == post.id
    assert "quote_ok" not in json.dumps(item.data)
    assert "warnings" not in item.data and "reused_from" not in item.data
    assert item.data["claims"][0]["text"] == _CLAIM_TEXT
    assert item.data["numbers"][0]["value"] == 5
    assert item.data["post_id"] == post.id
    assert stored.data["claims"][0]["quote_ok"] is True  # the original is intact


def test_add_from_extraction_twice_changes_nothing(db):
    post = _mkpost(db, _channel(db, 9702), 1)
    _extract(db, post, _extraction(post.id))
    first, _ = add_from_extraction(db, post.id)
    first.note = "рука"
    db.flush()

    second, created = add_from_extraction(db, post.id)

    assert created is False
    assert second.id == first.id and second.note == "рука"
    assert db.scalar(select(func.count()).select_from(GoldItem)) == 1


def test_add_from_extraction_needs_current_extraction(db):
    post = _mkpost(db, _channel(db, 9703), 1)
    with pytest.raises(LookupError):
        add_from_extraction(db, post.id)
    _extract(db, post, _extraction(post.id), is_current=False)
    with pytest.raises(LookupError):
        add_from_extraction(db, post.id)
    assert db.scalar(select(func.count()).select_from(GoldItem)) == 0


def test_update_item_saves_valid_json(db):
    post = _mkpost(db, _channel(db, 9704), 1)
    _gold(db, [post])
    item = db.scalar(select(GoldItem))
    raw = json.dumps({"skip": True, "summary": "реклама", "post_id": 123456})

    result = update_item(db, item.id, raw, "  заметка ")

    assert result.data["skip"] is True and result.data["summary"] == "реклама"
    assert result.data["post_id"] == post.id  # taken from the item, not from the text
    assert result.note == "заметка"


@pytest.mark.parametrize("raw", ["{не json", "[]", '{"claims": "abc"}'])
def test_update_item_rejects_bad_input(db, raw):
    post = _mkpost(db, _channel(db, 9705), 1)
    _gold(db, [post])
    item = db.scalar(select(GoldItem))
    before = copy.deepcopy(item.data)

    with pytest.raises(ValueError, match=r"[А-Яа-я]"):
        update_item(db, item.id, raw, "x")

    assert item.data == before and item.note is None


def test_update_and_delete_missing_item(db):
    with pytest.raises(LookupError):
        update_item(db, 999999, "{}", None)
    with pytest.raises(LookupError):
        delete_item(db, 999999)


def test_delete_item_keeps_post(db):
    post = _mkpost(db, _channel(db, 9706), 1)
    _gold(db, [post])
    item = db.scalar(select(GoldItem))

    delete_item(db, item.id)

    assert db.scalar(select(func.count()).select_from(GoldItem)) == 0
    assert db.get(Post, post.id) is not None


def test_run_gold_scores_and_writes_run(db):
    prompt = _prompt(db)
    channel = _channel(db, 9711)
    posts = [_mkpost(db, channel, n) for n in range(1, 4)]
    _gold(db, posts)
    llm = GoldLLM(model_id=seed_model_id(db))

    run = run_gold(db, prompt, llm)

    assert llm.calls == [[p.id for p in posts]]
    assert run.id is not None and run.prompt_id == prompt.id
    assert run.model == "fake-model" and run.model_id == seed_model_id(db)
    assert run.items == 3
    assert run.cost_usd == pytest.approx(0.01)
    assert run.scores["missing"] == 0
    assert run.scores["claims_precision"] == 1.0 and run.scores["claims_recall"] == 1.0
    assert run.scores["skip_accuracy"] == 1.0
    assert db.scalar(select(func.count()).select_from(GoldRun)) == 1


def test_run_gold_missing_post_is_scored_missing(db):
    prompt = _prompt(db)
    channel = _channel(db, 9712)
    posts = [_mkpost(db, channel, n) for n in range(1, 4)]
    _gold(db, posts)
    llm = GoldLLM(omit={posts[1].id})

    run = run_gold(db, prompt, llm)

    assert run.items == 3
    assert run.scores["missing"] == 1
    assert run.scores["claims_recall"] == 1.0  # the others are scored
    assert len(llm.calls) == 2  # the missing post was asked for once more
    assert llm.calls[1] == [posts[1].id]
    assert run.cost_usd == pytest.approx(0.02)


def test_run_gold_batches_per_channel(db):
    prompt = _prompt(db)
    big = _channel(db, 9713)
    other = _channel(db, 9714)
    posts = [_mkpost(db, big, n) for n in range(1, BATCH_SIZE + 2)] + [_mkpost(db, other, 1)]
    _gold(db, posts)
    llm = GoldLLM()

    run = run_gold(db, prompt, llm)

    owners = {p.id: p.channel_id for p in posts}
    assert sorted(len(call) for call in llm.calls) == [1, 1, BATCH_SIZE]
    assert all(len({owners[i] for i in call}) == 1 for call in llm.calls)
    assert run.items == len(posts) and run.scores["missing"] == 0


def test_run_gold_rejected_post_is_missing(db):
    prompt = _prompt(db)
    channel = _channel(db, 9715)
    posts = [_mkpost(db, channel, n) for n in range(1, 4)]
    _gold(db, posts)

    run = run_gold(db, prompt, GoldLLM(reject={posts[2].id}))

    assert run.scores["missing"] == 1  # the batch was halved down to the refused post
    assert run.scores["claims_recall"] == 1.0


def test_run_gold_unusable_answers_make_all_missing(db):
    prompt = _prompt(db)
    channel = _channel(db, 9717)
    posts = [_mkpost(db, channel, n) for n in range(1, 4)]
    _gold(db, posts)
    llm = GoldLLM(bad=True)

    run = run_gold(db, prompt, llm)

    assert len(llm.calls) == 2  # the first call and one retry
    assert run.scores["missing"] == 3 and run.scores["skip_accuracy"] is None
    assert run.cost_usd == 0.0
    assert run.model == "fake"


def test_run_gold_budget_exceeded_writes_nothing(db):
    prompt = _prompt(db)
    _gold(db, [_mkpost(db, _channel(db, 9716), 1)])

    with pytest.raises(BudgetExceeded):
        run_gold(db, prompt, GoldLLM(error=BudgetExceeded("limit")))

    assert db.scalar(select(func.count()).select_from(GoldRun)) == 0


def test_run_gold_empty_gold_does_not_call_llm(db):
    llm = GoldLLM()
    with pytest.raises(ValueError, match="Эталон пуст"):
        run_gold(db, _prompt(db), llm)
    assert llm.calls == []


def test_update_item_uses_topics_setting(db):
    from core.db.settings import set_setting

    post = _mkpost(db, _channel(db, 9705), 1)
    _gold(db, [post])
    item = db.scalar(select(GoldItem))
    set_setting(db, "topics", [{"code": "ai_tech", "title": "ИИ", "hint": ""}])
    raw = json.dumps({"summary": "x", "topics": ["ai_tech", "politics"]})

    result = update_item(db, item.id, raw, None)

    assert result.data["topics"] == ["ai_tech"]
