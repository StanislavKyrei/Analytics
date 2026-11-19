import json
from collections.abc import Iterator
from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.db.models import (
    Channel,
    Extraction,
    LlmUsage,
    Metric,
    MetricRun,
    MetricValue,
    Post,
    PromptSnapshot,
)
from core.db.settings import set_setting
from core.llm_gateway import BudgetExceeded, LLMBadResponse, LLMResult, PeakHoursDeferred
from core.llm_gateway import registry as reg
from core.metrics.runs import create_run
from core.metrics.store import (
    METRIC_INSTRUCTION_MAX,
    METRIC_NAME_MAX,
    create_metric,
    set_status,
)
from core.prompts import DEFAULT_PROMPTS_DIR, save_snapshot, sync_prompt_files
from tests.test_llm_registry import new_model, new_provider, route, seed_model_id
from web.app import app
from web.deps import get_llm, get_session
from web.routes.metrics import (
    NO_GROUP,
    _trial_channels,
    build_applies_to,
    group_metrics,
    history_view,
    parse_params,
    plural_posts,
    progress_percent,
    run_rows,
    scope_label,
    trial_posts,
)
from web.templating import format_metric_value


@pytest.fixture
def client(db: Session, monkeypatch) -> Iterator[TestClient]:
    monkeypatch.setattr("web.templating.session_factory", lambda: nullcontext(db))
    app.dependency_overrides[get_session] = lambda: db
    yield TestClient(app, follow_redirects=False)
    app.dependency_overrides.clear()


def make_metric(db: Session, code="tone_test", **kw) -> Metric:
    values = dict(
        code=code,
        name="Тон теста",
        instruction="Определи тон поста.",
        type="scale",
        params={"min": -2, "max": 2},
    )
    metric = create_metric(db, **(values | kw))
    db.commit()
    return metric


def form_data(**kw) -> dict:
    data = {
        "name": "Новая метрика",
        "code": "new_metric",
        "instruction": "Определи что-нибудь.",
        "type": "scale",
        "params": '{"min": -2, "max": 2}',
        "scope": "all",
        "group": "",
    }
    return data | kw


def by_code(db: Session, code: str) -> Metric | None:
    db.expire_all()
    return db.scalar(select(Metric).where(Metric.code == code))


# --- Pure helpers ---


def test_parse_params():
    assert parse_params("") == {}
    assert parse_params('{"min": 1}') == {"min": 1}
    with pytest.raises(ValueError, match="некорректный JSON"):
        parse_params("{min: 1")
    with pytest.raises(ValueError, match="объектом JSON"):
        parse_params("[1, 2]")


def test_build_applies_to():
    assert build_applies_to("all", ["x"], ["1"]) == {"all": True}
    assert build_applies_to("roles", ["Банкир"], []) == {"roles": ["Банкир"]}
    assert build_applies_to("channels", [], ["3", "5"]) == {"channel_ids": [3, 5]}
    with pytest.raises(ValueError, match="роль"):
        build_applies_to("roles", [], [])
    with pytest.raises(ValueError, match="канал"):
        build_applies_to("channels", [], [])
    with pytest.raises(ValueError, match="id канала"):
        build_applies_to("channels", [], ["abc"])


def test_scope_label():
    assert scope_label({"all": True}) == "все каналы"
    assert scope_label(None) == "все каналы"
    assert scope_label({"roles": ["a", "b"]}) == "роли: a, b"
    assert scope_label({"channel_ids": [1, 2, 3]}) == "каналы: 3"


def test_group_metrics_no_group_last(db: Session):
    a = make_metric(db, code="m_a", name="Б", group_name="Позиции")
    b = make_metric(db, code="m_b", name="А")
    c = make_metric(db, code="m_c", name="А2", group_name="Авторы")
    groups = group_metrics([a, b, c])
    assert [g for g, _ in groups] == ["Авторы", "Позиции", NO_GROUP]


def test_history_view_newest_first(db: Session):
    from core.metrics.store import update_metric

    m = make_metric(db)
    update_metric(db, m, instruction="Новая инструкция.")
    update_metric(db, m, params={"min": -3, "max": 3})
    rows = history_view(m)
    assert [r["version"] for r in rows] == [3, 2, 1]
    assert rows[0]["current"] and not rows[1]["current"]
    assert rows[2]["instruction"] == "Определи тон поста."
    assert rows[2]["changed_at"] is not None


# --- Pages ---


def test_list_by_groups(client: TestClient, db: Session):
    make_metric(db, code="m_pos", name="Позиция РФ", group_name="Позиции")
    make_metric(db, code="m_free", name="Без группы метрика", applies_to={"roles": ["Банкир"]})
    page = client.get("/metrics")
    assert page.status_code == 200
    assert "Позиции" in page.text and NO_GROUP in page.text
    assert "Позиция РФ" in page.text and "черновик" in page.text
    assert "роли: Банкир" in page.text
    assert f"/metrics/{by_code(db, 'm_pos').id}" in page.text


def test_new_form_lists_roles_and_channels(client: TestClient, db: Session):
    set_setting(db, "roles", ["Банкир", "Аналитик"])
    db.add(Channel(tg_id=1, username="alive", title="Живой", status="active"))
    db.add(Channel(tg_id=2, username="dead", title="Отклонённый", status="rejected"))
    db.commit()
    page = client.get("/metrics/new")
    assert page.status_code == 200
    assert "Банкир" in page.text and "Аналитик" in page.text
    assert "Живой" in page.text and "Отклонённый" not in page.text


def test_create_metric(client: TestClient, db: Session):
    response = client.post("/metrics", data=form_data(group="Позиции"))
    metric = by_code(db, "new_metric")
    assert response.status_code == 303
    assert response.headers["location"] == f"/metrics/{metric.id}"
    assert metric.status == "draft" and metric.version == 1
    assert metric.params == {"min": -2, "max": 2}
    assert metric.applies_to == {"all": True} and metric.group_name == "Позиции"
    assert client.get(response.headers["location"]).status_code == 200


def test_create_with_roles_and_channels(client: TestClient, db: Session):
    channel = Channel(tg_id=1, username="alive", title="Живой", status="active")
    db.add(channel)
    db.commit()
    client.post("/metrics", data=form_data(code="by_role", scope="roles", roles=["Банкир"]))
    client.post(
        "/metrics",
        data=form_data(code="by_chan", scope="channels", channels=[str(channel.id)]),
    )
    assert by_code(db, "by_role").applies_to == {"roles": ["Банкир"]}
    assert by_code(db, "by_chan").applies_to == {"channel_ids": [channel.id]}


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"params": "{min: -2"}, "некорректный JSON"),
        ({"params": '{"min": 2, "max": -2}'}, "min должен быть меньше max"),
        ({"params": "{}"}, "нужен параметр min"),
        ({"type": "choice", "params": "{}"}, "options"),
        ({"code": "Bad Code"}, "Код метрики"),
        ({"instruction": "  "}, "Инструкция"),
        ({"scope": "roles"}, "хотя бы одну роль"),
    ],
)
def test_create_errors_show_message_and_keep_input(
    client: TestClient, db: Session, overrides, message
):
    response = client.post("/metrics", data=form_data(**overrides))
    assert response.status_code == 400
    assert message in response.text
    assert "Новая метрика" in response.text  # the typed name is shown again
    assert by_code(db, overrides.get("code", "new_metric")) is None


@pytest.mark.parametrize(
    "overrides",
    [{"name": "я" * (METRIC_NAME_MAX + 1)}, {"instruction": "я" * (METRIC_INSTRUCTION_MAX + 1)}],
)
def test_create_too_long_text_is_400(client: TestClient, db: Session, overrides):
    response = client.post("/metrics", data=form_data(**overrides))
    assert response.status_code == 400
    assert "не длиннее" in response.text
    assert by_code(db, "new_metric") is None


def test_create_duplicate_code(client: TestClient, db: Session):
    make_metric(db, code="new_metric")
    response = client.post("/metrics", data=form_data())
    assert response.status_code == 400
    assert "уже существует" in response.text


def test_edit_form_shows_values_and_warning(client: TestClient, db: Session):
    m = make_metric(db, group_name="Позиции")
    page = client.get(f"/metrics/{m.id}/edit")
    assert page.status_code == 200
    assert "создаст новую версию" in page.text
    assert "Определи тон поста." in page.text
    assert 'name="code" value="tone_test" readonly' in page.text


def test_edit_instruction_bumps_version(client: TestClient, db: Session):
    m = make_metric(db)
    data = form_data(instruction="Другая инструкция.", name="Тон теста", params="")
    data["params"] = json.dumps({"min": -2, "max": 2})
    response = client.post(f"/metrics/{m.id}", data=data)
    assert response.status_code == 303
    m = by_code(db, "tone_test")
    assert m.version == 2 and m.instruction == "Другая инструкция."
    assert m.history[0]["version"] == 1 and m.history[0]["instruction"] == "Определи тон поста."
    assert m.code == "tone_test"  # code from the form is ignored


def test_edit_params_and_type_bump_version(client: TestClient, db: Session):
    m = make_metric(db)
    client.post(f"/metrics/{m.id}", data=form_data(params='{"min": -3, "max": 3}', name="Тон"))
    assert by_code(db, "tone_test").version == 2
    client.post(f"/metrics/{m.id}", data=form_data(type="boolean", params="{}", name="Тон"))
    m = by_code(db, "tone_test")
    assert m.version == 3 and m.type == "boolean" and m.params == {}


def test_edit_name_group_scope_keeps_version(client: TestClient, db: Session):
    m = make_metric(db)
    data = form_data(
        name="Другое имя",
        instruction=m.instruction,
        scope="roles",
        roles=["Банкир"],
        group="Новая группа",
    )
    response = client.post(f"/metrics/{m.id}", data=data)
    assert response.status_code == 303
    m = by_code(db, "tone_test")
    assert m.version == 1 and m.history == []
    assert m.name == "Другое имя" and m.group_name == "Новая группа"
    assert m.applies_to == {"roles": ["Банкир"]}


def test_edit_invalid_params_changes_nothing(client: TestClient, db: Session):
    m = make_metric(db)
    response = client.post(f"/metrics/{m.id}", data=form_data(params='{"min": 5, "max": 1}'))
    assert response.status_code == 400
    assert "min должен быть меньше max" in response.text
    m = by_code(db, "tone_test")
    assert m.version == 1 and m.params == {"min": -2, "max": 2}


def test_unknown_metric_is_404(client: TestClient):
    assert client.get("/metrics/999999").status_code == 404
    assert client.get("/metrics/999999/edit").status_code == 404
    assert client.post("/metrics/999999", data=form_data()).status_code == 404
    assert client.post("/metrics/999999/status", data={"status": "active"}).status_code == 404


def test_enable_and_disable_htmx(client: TestClient, db: Session):
    m = make_metric(db)
    headers = {"HX-Request": "true"}

    on = client.post(f"/metrics/{m.id}/status", data={"status": "active"}, headers=headers)
    assert on.status_code == 200
    assert by_code(db, "tone_test").status == "active"
    assert f'id="metric-{m.id}"' in on.text and "включена" in on.text
    assert "Выключить" in on.text and "<html" not in on.text

    off = client.post(f"/metrics/{m.id}/status", data={"status": "off"}, headers=headers)
    assert by_code(db, "tone_test").status == "off"
    assert "выключена" in off.text and "Включить" in off.text


def test_status_without_htmx_redirects(client: TestClient, db: Session):
    m = make_metric(db)
    response = client.post(f"/metrics/{m.id}/status", data={"status": "active"})
    assert response.status_code == 303 and response.headers["location"] == "/metrics"
    assert by_code(db, "tone_test").status == "active"


def test_status_rejects_unknown_value(client: TestClient, db: Session):
    m = make_metric(db)
    response = client.post(f"/metrics/{m.id}/status", data={"status": "deleted"})
    assert response.status_code == 400
    assert by_code(db, "tone_test").status == "draft"


def test_status_change_keeps_version(client: TestClient, db: Session):
    m = make_metric(db)
    client.post(f"/metrics/{m.id}/status", data={"status": "active"})
    assert by_code(db, "tone_test").version == 1


def test_metric_page_shows_versions(client: TestClient, db: Session):
    m = make_metric(db)
    client.post(f"/metrics/{m.id}", data=form_data(instruction="Вторая версия.", name="Тон"))
    page = client.get(f"/metrics/{m.id}")
    assert page.status_code == 200
    assert "Вторая версия." in page.text and "Определи тон поста." in page.text
    assert "(текущая)" in page.text


# --- Trial run ---


class FakeLLM:
    def __init__(self, answer=None, cost=0.002):
        self.answer = answer
        self.cost = cost
        self.calls = []

    def __call__(self, session, **kwargs):
        self.calls.append(kwargs)
        if isinstance(self.answer, Exception):
            raise self.answer
        return LLMResult(text="", data=self.answer, cost_usd=self.cost, model="fake-model")


def use_llm(llm) -> None:
    app.dependency_overrides[get_llm] = lambda: llm


def make_channel(db: Session, tg_id=7001, title="Канал проб") -> Channel:
    channel = Channel(tg_id=tg_id, username=f"chan{tg_id}", title=title, status="active")
    db.add(channel)
    db.flush()
    return channel


def add_posts(db: Session, channel: Channel, n: int, *, status="done", first_msg=1) -> list[Post]:
    posts = []
    for i in range(n):
        post = Post(
            channel_id=channel.id,
            tg_msg_id=first_msg + i,
            date=datetime(2026, 11, 1, tzinfo=UTC) + timedelta(hours=first_msg + i),
            text=f"Текст поста {first_msg + i}",
            url=f"https://t.me/chan{channel.tg_id}/{first_msg + i}" if i % 2 == 0 else None,
            status=status,
        )
        db.add(post)
        posts.append(post)
    db.flush()
    return posts


def trial_setup(db: Session):
    sync_prompt_files(db, DEFAULT_PROMPTS_DIR)
    return make_metric(db), make_channel(db)


def run_trial(client, metric, channel, mode="last10"):
    return client.post(f"/metrics/{metric.id}/trial", data={"channel_id": channel.id, "mode": mode})


def test_plural_posts_and_format_value():
    assert [plural_posts(n) for n in (1, 2, 5, 11, 21, 12)] == [
        "1 пост",
        "2 поста",
        "5 постов",
        "11 постов",
        "21 пост",
        "12 постов",
    ]
    assert format_metric_value(True, "boolean") == "да"
    assert format_metric_value(False, "boolean") == "нет"
    assert format_metric_value(["Китай: уголь", "Индия: газ"], "list") == "Китай: уголь, Индия: газ"
    assert format_metric_value(None, "scale") == "нет значения"
    assert format_metric_value([], "list") == "нет значения"
    assert format_metric_value(-2, "scale") == "-2"
    assert format_metric_value(1.5, "number") == "1.5"
    assert format_metric_value(2.0, "number") == "2"
    assert format_metric_value(3.14159, "number") == "3.14"


def test_trial_posts_last10_and_review(db: Session):
    channel = make_channel(db)
    other = make_channel(db, tg_id=7002)
    posts = add_posts(db, channel, 12)
    add_posts(db, channel, 2, status="new", first_msg=50)  # not processed: not in the sample
    add_posts(db, other, 3)
    db.commit()
    sample = trial_posts(db, channel.id, "last10")
    assert [p.id for p in sample] == [p.id for p in reversed(posts[2:])]

    db.add(PromptSnapshot(hash="h" * 64, text="x"))
    db.flush()
    for post, review, current in [
        (posts[0], "ok", True),
        (posts[1], None, True),
        (posts[2], "wrong", False),  # an old extraction: not the current one
        (posts[3], "wrong", True),
    ]:
        db.add(
            Extraction(
                post_id=post.id,
                snapshot_hash="h" * 64,
                model="m",
                data={},
                review=review,
                is_current=current,
            )
        )
    db.commit()
    reviewed = trial_posts(db, channel.id, "review")
    assert [p.id for p in reviewed] == [posts[3].id, posts[0].id]


def test_metric_page_has_trial_form_with_estimate(client, db: Session):
    metric, channel = trial_setup(db)
    add_posts(db, channel, 3)
    db.commit()
    page = client.get(f"/metrics/{metric.id}")
    assert page.status_code == 200
    assert "Пробный прогон" in page.text
    assert f'hx-post="/metrics/{metric.id}/trial"' in page.text
    assert "Канал проб" in page.text
    assert "Запустить (≈ $0.0003, 3 поста)" in page.text  # fallback price 0.0001 per post


def test_trial_estimate_fragment(client, db: Session):
    metric, channel = trial_setup(db)
    add_posts(db, channel, 12)
    empty = make_channel(db, tg_id=7003, title="Пустой")
    db.commit()
    url = f"/metrics/{metric.id}/trial/estimate"
    page = client.get(url, params={"channel_id": channel.id, "mode": "last10"})
    assert "Запустить (≈ $0.0010, 10 постов)" in page.text
    page = client.get(url, params={"channel_id": empty.id, "mode": "last10"})
    assert "Нет подходящих постов" in page.text
    assert "disabled" in page.text
    page = client.get(url, params={"channel_id": channel.id, "mode": "review"})
    assert "Нет подходящих постов" in page.text
    assert client.get(url, params={"mode": "zzz"}).status_code == 400


def test_trial_run_shows_table_and_writes_nothing(client, db: Session):
    metric, channel = trial_setup(db)
    oldest, middle, newest = add_posts(db, channel, 3)
    db.commit()
    llm = FakeLLM(
        {"values": {str(newest.id): 2, str(middle.id): None, str(oldest.id): 99, "424242": 1}},
        cost=0.0123,
    )
    use_llm(llm)

    response = run_trial(client, metric, channel)
    assert response.status_code == 200
    page = response.text
    assert "$0.0123" in page
    assert newest.url in page  # a post with a url: a link
    assert f"пост №{middle.id}" in page  # a post without a url
    assert "Текст поста 2" in page
    assert "нет значения" in page
    assert "отброшено ответов модели: 2" in page  # out of range value + foreign post id
    assert "<td>2</td>" in page
    assert len(llm.calls) == 1
    call = llm.calls[0]
    assert (call["purpose"], call["priority"], call["items"]) == ("metric_trial", "daily", 3)
    assert db.scalar(select(func.count()).select_from(MetricValue)) == 0
    db.expire_all()
    assert db.get(Metric, metric.id).version == 1


def second_model(db: Session):
    model = new_model(db, new_provider(db), name="other-m", label="Другая модель")
    db.commit()
    return model


def run_trial_with_model(client, metric, channel, raw):
    return client.post(
        f"/metrics/{metric.id}/trial",
        data={"channel_id": channel.id, "mode": "last10", "model_id": raw},
    )


def test_trial_run_without_model_id_calls_as_before_and_shows_the_model(client, db: Session):
    metric, channel = trial_setup(db)
    add_posts(db, channel, 2)
    db.commit()
    llm = FakeLLM({"values": {}})
    use_llm(llm)

    response = run_trial(client, metric, channel)
    empty = run_trial_with_model(client, metric, channel, "")

    assert response.status_code == empty.status_code == 200
    assert all("model_id" not in call for call in llm.calls) and len(llm.calls) == 2
    assert "Модель: <b>DeepSeek Flash</b> (deepseek-flash)" in response.text


def test_trial_run_with_model_id_passes_it_to_the_gateway(client, db: Session):
    metric, channel = trial_setup(db)
    add_posts(db, channel, 2)
    model = second_model(db)
    llm = FakeLLM({"values": {}})
    use_llm(llm)

    response = run_trial_with_model(client, metric, channel, str(model.id))

    assert response.status_code == 200
    assert [call["model_id"] for call in llm.calls] == [model.id]
    assert "Модель: <b>Другая модель</b> (other-m)" in response.text
    assert "Цена прогона:" in response.text


def test_trial_run_disabled_missing_or_bad_model_answers_400_without_a_call(client, db: Session):
    metric, channel = trial_setup(db)
    add_posts(db, channel, 2)
    model = second_model(db)
    reg.set_model_enabled(db, model.id, False)
    db.commit()
    llm = FakeLLM({"values": {}})
    use_llm(llm)

    for raw, text in [
        (str(model.id), "выключена"),
        ("999999", "не найдена"),
        ("abc", "Неверная модель"),
    ]:
        response = run_trial_with_model(client, metric, channel, raw)
        assert response.status_code == 400, raw
        assert text in response.text, raw
    assert llm.calls == []


def test_metric_page_model_select_has_enabled_models_and_selects_the_assigned(client, db: Session):
    metric, channel = trial_setup(db)
    assigned = second_model(db)
    off = new_model(db, new_provider(db, name="Third"), name="off-m", label="Выключенная")
    reg.set_model_enabled(db, off.id, False)
    reg.save_routes(db, route(db, metric_run=assigned.id))
    db.commit()

    page = client.get(f"/metrics/{metric.id}").text

    assert 'name="model_id"' in page
    assert f'<option value="{assigned.id}" selected>Другая модель</option>' in page
    assert f'<option value="{seed_model_id(db)}">DeepSeek Flash</option>' in page
    assert "Выключенная" not in page


def test_trial_run_boolean_and_list_values(client, db: Session):
    sync_prompt_files(db, DEFAULT_PROMPTS_DIR)
    channel = make_channel(db)
    posts = add_posts(db, channel, 2)
    boolean = make_metric(db, code="src", type="boolean", params={})
    lst = make_metric(db, code="needs", type="list", params={})
    db.commit()
    use_llm(FakeLLM({"values": {str(posts[0].id): True, str(posts[1].id): False}}))
    page = run_trial(client, boolean, channel).text
    assert "<td>да</td>" in page
    assert "<td>нет</td>" in page

    use_llm(FakeLLM({"values": {str(posts[0].id): ["Китай: уголь", "Индия: газ"]}}))
    page = run_trial(client, lst, channel).text
    assert "<td>Китай: уголь, Индия: газ</td>" in page


def test_trial_run_works_for_draft_metric_on_any_channel(client, db: Session):
    metric, channel = trial_setup(db)
    assert metric.status == "draft"
    metric.applies_to = {"channel_ids": [999999]}
    posts = add_posts(db, channel, 1)
    db.commit()
    use_llm(FakeLLM({"values": {str(posts[0].id): 1}}))
    response = run_trial(client, metric, channel)
    assert response.status_code == 200
    assert "<td>1</td>" in response.text


def test_trial_run_no_posts(client, db: Session):
    metric, channel = trial_setup(db)
    db.commit()
    llm = FakeLLM({"values": {}})
    use_llm(llm)
    response = run_trial(client, metric, channel, "review")
    assert response.status_code == 400
    assert "Нет подходящих постов" in response.text
    assert llm.calls == []


def test_trial_run_without_channel(client, db: Session):
    metric, _channel = trial_setup(db)
    db.commit()
    use_llm(FakeLLM({"values": {}}))
    response = client.post(f"/metrics/{metric.id}/trial", data={"mode": "last10"})
    assert response.status_code == 400
    assert "Выберите канал" in response.text


@pytest.mark.parametrize(
    ("error", "text"),
    [
        (BudgetExceeded("limit"), "лимит"),
        (PeakHoursDeferred("peak"), "часы пик"),
        (LLMBadResponse("bad"), "Ошибка обращения"),
    ],
)
def test_trial_run_llm_errors_answer_400(client, db: Session, error, text):
    metric, channel = trial_setup(db)
    add_posts(db, channel, 2)
    db.commit()
    use_llm(FakeLLM(error))
    response = run_trial(client, metric, channel)
    assert response.status_code == 400
    assert text in response.text
    assert db.scalar(select(func.count()).select_from(MetricValue)) == 0


def test_trial_run_without_active_prompt(client, db: Session):
    metric = make_metric(db)
    channel = make_channel(db)
    add_posts(db, channel, 1)
    db.commit()
    use_llm(FakeLLM({"values": {}}))
    response = run_trial(client, metric, channel)
    assert response.status_code == 400
    assert "Нет активного промпта" in response.text


def test_trial_unknown_metric_is_404(client, db: Session):
    use_llm(FakeLLM({"values": {}}))
    assert client.post("/metrics/999999/trial", data={"mode": "last10"}).status_code == 404


# --- Recompute over history ---


def run_setup(db: Session, n_posts=3, status="active"):
    """An active metric and a channel with `n_posts` done posts that have a current extraction."""
    metric = make_metric(db)
    set_status(db, metric, status)
    channel = make_channel(db)
    posts = add_posts(db, channel, n_posts)
    snapshot = save_snapshot(db, "prefix", None)
    db.flush()
    for post in posts:
        db.add(
            Extraction(post_id=post.id, snapshot_hash=snapshot, model="m", data={}, is_current=True)
        )
    db.commit()
    return metric, channel, posts


def test_progress_percent():
    assert progress_percent(0, 0, "pending") == 0
    assert progress_percent(0, 0, "done") == 100
    assert progress_percent(5, 10, "running") == 50
    assert progress_percent(1, 3, "running") == 33
    assert progress_percent(10, 10, "done") == 100
    assert progress_percent(12, 10, "running") == 100  # never above 100


def test_run_rows_names_and_flags(db: Session):
    metric, channel, _ = run_setup(db)
    everyone = create_run(db, metric, [], None)
    chosen = create_run(db, metric, [channel.id], date(2026, 11, 2))
    chosen.status = "done"
    db.commit()
    rows = run_rows(db, [everyone, chosen])
    assert rows[0]["channels"] == "все" and rows[0]["since"] == "вся история"
    assert rows[0]["status"] == "ожидает" and rows[0]["can_stop"]
    assert rows[1]["channels"] == "Канал проб" and rows[1]["since"] == "02.11.2026"
    assert rows[1]["status"] == "готово" and not rows[1]["can_stop"]


def test_metric_page_has_runs_block_only_for_active(client, db: Session):
    metric, _, _ = run_setup(db)
    page = client.get(f"/metrics/{metric.id}")
    assert "Посчитать для истории" in page.text
    assert f'hx-post="/metrics/{metric.id}/runs"' in page.text
    assert "К пересчёту: 3 поста, ≈ $0.0003" in page.text  # fallback price 0.0001 per post
    assert "Запусков пока не было." in page.text
    set_status(db, metric, "off")
    db.commit()
    page = client.get(f"/metrics/{metric.id}")
    assert "Посчитать для истории" not in page.text
    draft = make_metric(db, code="draft_one")
    set_status(db, draft, "draft")
    db.commit()
    assert "Посчитать для истории" not in client.get(f"/metrics/{draft.id}").text


def test_runs_form_lists_no_idle_channels_trial_keeps_them(client, db: Session):
    metric, channel, _ = run_setup(db)
    idle = {
        status: make_channel(db, tg_id=7100 + i, title=f"Спящий {status}")
        for i, status in enumerate(("paused", "archived", "rejected"))
    }
    for status, ch in idle.items():
        ch.status = status
    db.commit()
    page = client.get(f"/metrics/{metric.id}").text
    assert f'name="channels" value="{channel.id}"' in page
    for ch in idle.values():
        assert f'name="channels" value="{ch.id}"' not in page
    trial = _trial_channels(db)  # a trial run is an author action: paused and archived stay
    assert idle["paused"] in trial and idle["archived"] in trial
    assert idle["rejected"] not in trial


def test_runs_estimate_counts_posts_and_price(client, db: Session):
    metric, channel, _ = run_setup(db, n_posts=12)
    other = make_channel(db, tg_id=7002, title="Другой")
    add_posts(db, other, 4)  # no extraction: not counted
    db.commit()
    url = f"/metrics/{metric.id}/runs/estimate"
    page = client.get(url)
    assert page.status_code == 200
    assert "К пересчёту: 12 постов, ≈ $0.0012" in page.text
    assert "Подтвердить и запустить" in page.text
    page = client.get(url, params={"channels": [channel.id], "since": "2026-11-01"})
    assert "К пересчёту: 12 постов" in page.text
    page = client.get(url, params={"channels": [other.id]})
    assert "Нечего считать" in page.text and "disabled" in page.text
    page = client.get(url, params={"since": "2030-01-01"})
    assert "Нечего считать" in page.text


def test_runs_estimate_uses_average_price(client, db: Session):
    metric, _, _ = run_setup(db, n_posts=4)
    db.add(
        LlmUsage(
            purpose="metric_run",
            priority="backfill",
            model="m",
            model_id=seed_model_id(db),
            cost_usd=0.1,
            items=10,
        )
    )
    db.commit()
    page = client.get(f"/metrics/{metric.id}/runs/estimate")
    assert "К пересчёту: 4 поста, ≈ $0.0400" in page.text  # 0.01 per post


def test_runs_estimate_errors(client, db: Session):
    metric, _, _ = run_setup(db)
    url = f"/metrics/{metric.id}/runs/estimate"
    bad_date = client.get(url, params={"since": "01.11.2026"})
    assert bad_date.status_code == 400 and "ГГГГ-ММ-ДД" in bad_date.text
    assert client.get(url, params={"channels": "abc"}).status_code == 400
    assert client.get("/metrics/999999/runs/estimate").status_code == 404
    set_status(db, metric, "off")
    db.commit()
    off = client.get(url)
    assert off.status_code == 400 and "Метрика не включена" in off.text


def test_runs_create_queues_a_run(client, db: Session):
    metric, channel, _ = run_setup(db)
    response = client.post(
        f"/metrics/{metric.id}/runs", data={"channels": [channel.id], "since": "2026-11-01"}
    )
    assert response.status_code == 200
    run = db.scalar(select(MetricRun))
    assert run.metric_id == metric.id and run.metric_version == metric.version
    assert run.status == "pending" and run.total == 3 and run.done == 0
    assert run.channel_ids == [channel.id] and run.since == date(2026, 11, 1)
    assert 'id="metric-runs"' in response.text
    assert 'hx-trigger="every 5s"' in response.text  # a working run: polling
    assert "отправлено 0 из 3 (0 %)" in response.text and "ожидает" in response.text
    assert "Остановить" in response.text and "Канал проб" in response.text


def test_runs_create_for_all_channels_and_whole_history(client, db: Session):
    metric, _, _ = run_setup(db)
    assert client.post(f"/metrics/{metric.id}/runs", data={"since": ""}).status_code == 200
    run = db.scalar(select(MetricRun))
    assert run.channel_ids == [] and run.since is None and run.total == 3


def test_runs_create_errors_make_no_run(client, db: Session):
    metric, channel, _ = run_setup(db)
    url = f"/metrics/{metric.id}/runs"
    nothing = client.post(url, data={"since": "2030-01-01"})
    assert nothing.status_code == 400 and "Нечего считать" in nothing.text
    bad = client.post(url, data={"since": "завтра"})
    assert bad.status_code == 400 and "ГГГГ-ММ-ДД" in bad.text
    assert client.post(url, data={"channels": "999999"}).status_code == 400
    assert client.post("/metrics/999999/runs", data={}).status_code == 404
    set_status(db, metric, "off")
    db.commit()
    off = client.post(url, data={})
    assert off.status_code == 400 and "Метрика не включена" in off.text
    assert db.scalar(select(func.count()).select_from(MetricRun)) == 0


def test_runs_list_shows_progress_and_stops_polling_when_idle(client, db: Session):
    metric, _, _ = run_setup(db, n_posts=4)
    run = create_run(db, metric, [], None)
    run.status, run.done, run.values_saved, run.cost_usd = "running", 1, 0, 0.0123
    db.commit()
    page = client.get(f"/metrics/{metric.id}/runs")
    assert "отправлено 1 из 4 (25 %)" in page.text and "идёт" in page.text
    assert "получено значений 0" in page.text and "потрачено $0.0123" in page.text
    assert 'hx-trigger="every 5s"' in page.text
    run.status, run.done, run.values_saved = "done", 4, 3
    db.commit()
    page = client.get(f"/metrics/{metric.id}/runs")
    assert "отправлено 4 из 4 (100 %)" in page.text and "готово" in page.text
    assert "получено значений 3" in page.text
    assert "hx-trigger" not in page.text and "Остановить" not in page.text


def test_runs_list_done_run_is_100_percent_even_if_sent_differs_from_total(client, db: Session):
    metric, _, _ = run_setup(db, n_posts=4)
    run = create_run(db, metric, [], None)
    run.status, run.done, run.values_saved = "done", 2, 1  # skipped by the model / total changed
    db.commit()
    page = client.get(f"/metrics/{metric.id}/runs")
    assert "отправлено 2 из 4 (100 %)" in page.text and 'value="100"' in page.text
    run.status, run.done = "running", 6  # more sent than counted: still capped
    db.commit()
    page = client.get(f"/metrics/{metric.id}/runs")
    assert "отправлено 6 из 4 (100 %)" in page.text


def test_runs_estimate_counts_only_posts_of_channels_with_the_role(client, db: Session):
    metric = make_metric(db, code="role_metric", applies_to={"roles": ["Аналитик"]})
    set_status(db, metric, "active")
    analyst = make_channel(db)
    analyst.role_main = "Аналитик"
    extra = make_channel(db, tg_id=7002, title="Второй")
    extra.role_main, extra.role_extra = "Новости", "Аналитик"
    news = make_channel(db, tg_id=7003, title="Новости")
    news.role_main = "Новости"
    snapshot = save_snapshot(db, "prefix", None)
    for ch, n in ((analyst, 3), (extra, 2), (news, 5)):
        for post in add_posts(db, ch, n):
            db.add(
                Extraction(
                    post_id=post.id, snapshot_hash=snapshot, model="m", data={}, is_current=True
                )
            )
    db.commit()
    url = f"/metrics/{metric.id}/runs/estimate"
    assert "К пересчёту: 5 постов, ≈ $0.0005" in client.get(url).text  # 3 + 2, not the news 5
    only_news = client.get(url, params={"channels": [news.id]})
    assert "Нечего считать" in only_news.text
    assert "К пересчёту: 3 поста" in client.get(url, params={"channels": [analyst.id]}).text
    created = client.post(f"/metrics/{metric.id}/runs", data={})
    assert created.status_code == 200
    assert db.scalar(select(MetricRun)).total == 5


def test_runs_stop(client, db: Session):
    metric, _, _ = run_setup(db)
    run = create_run(db, metric, [], None)
    db.commit()
    response = client.post(f"/metrics/{metric.id}/runs/{run.id}/stop")
    assert response.status_code == 200
    db.expire_all()
    assert db.get(MetricRun, run.id).status == "stopped"
    assert "остановлено" in response.text and "Остановить" not in response.text
    assert "hx-trigger" not in response.text
    # a finished run is not changed by a repeated stop
    run.status = "done"
    db.commit()
    client.post(f"/metrics/{metric.id}/runs/{run.id}/stop")
    db.expire_all()
    assert db.get(MetricRun, run.id).status == "done"


def test_runs_stop_running_run_keeps_progress(client, db: Session):
    metric, _, _ = run_setup(db)
    run = create_run(db, metric, [], None)
    run.status, run.done, run.values_saved, run.cost_usd = "running", 2, 1, 0.01
    db.commit()
    page = client.post(f"/metrics/{metric.id}/runs/{run.id}/stop")
    db.expire_all()
    stopped = db.get(MetricRun, run.id)
    assert stopped.status == "stopped" and (stopped.done, stopped.values_saved) == (2, 1)
    assert "остановлено" in page.text and "отправлено 2 из 3 (66 %)" in page.text


def test_runs_stop_foreign_or_unknown_run_is_404(client, db: Session):
    metric, _, _ = run_setup(db)
    other = make_metric(db, code="other_metric")
    set_status(db, other, "active")
    foreign = create_run(db, other, [], None)
    db.commit()
    assert client.post(f"/metrics/{metric.id}/runs/{foreign.id}/stop").status_code == 404
    assert client.post(f"/metrics/{metric.id}/runs/999999/stop").status_code == 404
    db.expire_all()
    assert db.get(MetricRun, foreign.id).status == "pending"
