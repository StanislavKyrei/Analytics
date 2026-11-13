import logging
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from core.db.models import Channel, Extraction, Metric, MetricValue, Post, PromptSnapshot
from core.metrics.store import (
    METRIC_INSTRUCTION_MAX,
    METRIC_NAME_MAX,
    active_metrics_for,
    create_metric,
    metrics_block,
    save_values,
    set_status,
    update_metric,
)


def _metric(db, code="tone_x", type_="scale", params=None, **kw):
    if params is None and type_ == "scale":
        params = {"min": 1, "max": 5}
    kw.setdefault("name", "Тон")
    kw.setdefault("instruction", "Оцени тон поста")
    return create_metric(db, code=code, type=type_, params=params, **kw)


def _channel(db, tg_id, role_main=None, role_extra=None):
    channel = Channel(
        tg_id=tg_id,
        username=f"mch{tg_id}",
        status="active",
        role_main=role_main,
        role_extra=role_extra,
    )
    db.add(channel)
    db.flush()
    return channel


def _post(db, channel, n=1):
    post = Post(
        channel_id=channel.id,
        tg_msg_id=n,
        date=datetime(2026, 11, 1, tzinfo=UTC),
        text="текст",
    )
    db.add(post)
    db.flush()
    return post


def _values(db, post):
    return {
        (mv.metric_id, mv.metric_version): mv.value
        for mv in db.scalars(select(MetricValue).where(MetricValue.post_id == post.id))
    }


# ---- create_metric ----


def test_create_defaults(db):
    m = _metric(db)
    assert m.id is not None
    assert (m.version, m.status, m.history) == (1, "draft", [])
    assert m.applies_to == {"all": True}
    assert m.params == {"min": 1, "max": 5}


def test_create_rejects_bad_input(db):
    _metric(db, code="dup_code")
    for kw in (
        {"code": "Bad"},
        {"code": "1abc"},
        {"code": "a"},
        {"code": "a" * 42},
        {"code": "dup_code"},
        {"code": "ok_code", "name": " "},
        {"code": "ok_code", "instruction": ""},
        {"code": "ok_code", "status": "weird"},
        {"code": "ok_code", "params": {"min": 5, "max": 1}},
        {"code": "ok_code", "applies_to": {"roles": []}},
    ):
        with pytest.raises(ValueError):
            _metric(db, **kw)
    with pytest.raises(ValueError):
        _metric(db, code="ok_code", type_="float")


def test_create_text_length_limits(db):
    m = _metric(
        db, code="max_ok", name="я" * METRIC_NAME_MAX, instruction="я" * METRIC_INSTRUCTION_MAX
    )
    assert (len(m.name), len(m.instruction)) == (METRIC_NAME_MAX, METRIC_INSTRUCTION_MAX)

    with pytest.raises(ValueError, match="не длиннее"):
        _metric(db, code="long_name", name="я" * (METRIC_NAME_MAX + 1))
    with pytest.raises(ValueError, match="не длиннее"):
        _metric(db, code="long_instr", instruction="я" * (METRIC_INSTRUCTION_MAX + 1))
    codes = set(db.scalars(select(Metric.code)))
    assert "max_ok" in codes and not codes & {"long_name", "long_instr"}


# ---- update_metric ----


def test_update_text_length_limits_change_nothing(db):
    m = _metric(db)
    update_metric(db, m, name="я" * METRIC_NAME_MAX, instruction="я" * METRIC_INSTRUCTION_MAX)
    assert m.version == 2

    with pytest.raises(ValueError, match="не длиннее"):
        update_metric(db, m, name="я" * (METRIC_NAME_MAX + 1))
    with pytest.raises(ValueError, match="не длиннее"):
        update_metric(db, m, instruction="я" * (METRIC_INSTRUCTION_MAX + 1))
    assert (len(m.name), len(m.instruction), m.version) == (
        METRIC_NAME_MAX,
        METRIC_INSTRUCTION_MAX,
        2,
    )


def test_update_instruction_bumps_version_and_writes_history(db):
    m = _metric(db)
    update_metric(db, m, instruction="Новая инструкция")
    assert m.version == 2
    assert m.instruction == "Новая инструкция"
    assert len(m.history) == 1
    h = m.history[0]
    assert (h["version"], h["instruction"], h["type"], h["params"]) == (
        1,
        "Оцени тон поста",
        "scale",
        {"min": 1, "max": 5},
    )
    assert datetime.fromisoformat(h["changed_at"]).tzinfo is not None

    update_metric(db, m, params={"min": 1, "max": 10})
    assert m.version == 3
    assert [x["version"] for x in m.history] == [1, 2]
    assert m.history[1]["params"] == {"min": 1, "max": 5}


def test_update_type_bumps_version_and_revalidates_params(db):
    m = _metric(db)
    with pytest.raises(ValueError):
        update_metric(db, m, type="choice")  # scale params are not choice params
    assert m.version == 1
    update_metric(db, m, type="boolean", params={})
    assert (m.version, m.type, m.params) == (2, "boolean", {})
    assert m.history[0]["type"] == "scale"


def test_update_same_values_and_plain_fields_keep_version(db):
    m = _metric(db)
    update_metric(db, m, instruction="Оцени тон поста", params={"min": 1, "max": 5}, type="scale")
    assert (m.version, m.history) == (1, [])
    update_metric(db, m, name="Другое имя", group_name="Тон", applies_to={"roles": ["Аналитик"]})
    assert (m.version, m.history) == (1, [])
    assert (m.name, m.group_name, m.applies_to) == ("Другое имя", "Тон", {"roles": ["Аналитик"]})
    with pytest.raises(ValueError):
        update_metric(db, m, applies_to={"all": False})
    with pytest.raises(ValueError):
        update_metric(db, m, code="other")
    with pytest.raises(ValueError):
        update_metric(db, m, instruction=" ")


def test_update_persists_history_in_db(db):
    m = _metric(db)
    update_metric(db, m, instruction="v2")
    update_metric(db, m, instruction="v3")
    db.expire_all()
    fresh = db.get(Metric, m.id)
    assert fresh.version == 3
    assert [x["instruction"] for x in fresh.history] == ["Оцени тон поста", "v2"]


def test_set_status(db):
    m = _metric(db)
    set_status(db, m, "active")
    assert m.status == "active"
    set_status(db, m, "off")
    assert m.status == "off"
    with pytest.raises(ValueError):
        set_status(db, m, "deleted")


# ---- active_metrics_for / metrics_block ----


def test_active_metrics_for_filters_status_and_scope(db):
    ch = _channel(db, 9701, role_main="Аналитик", role_extra="Репортёр")
    other = _channel(db, 9702, role_main="Блогер")
    _metric(db, code="zz_all", status="active")
    _metric(db, code="aa_role", status="active", applies_to={"roles": ["Репортёр"]})
    _metric(db, code="mm_draft", status="draft")
    _metric(db, code="oo_off", status="off")
    _metric(db, code="nn_wrong_role", status="active", applies_to={"roles": ["Блогер"]})
    _metric(db, code="pp_ids", status="active", applies_to={"channel_ids": [ch.id]})

    mine = [m.code for m in active_metrics_for(db, ch) if m.code in {"zz_all", "aa_role", "pp_ids"}]
    assert mine == ["aa_role", "pp_ids", "zz_all"]  # ordered by code
    codes = {m.code for m in active_metrics_for(db, ch)}
    assert not codes & {"mm_draft", "oo_off", "nn_wrong_role"}
    assert {m.code for m in active_metrics_for(db, other)} >= {"zz_all", "nn_wrong_role"}
    assert "aa_role" not in {m.code for m in active_metrics_for(db, other)}


def test_metrics_block_empty_and_content(db):
    assert metrics_block([]) == ""
    z = _metric(
        db, code="zeta", type_="choice", params={"options": ["да", "нет"]}, instruction="Выбери"
    )
    a = _metric(db, code="alpha", type_="boolean", instruction="Это прогноз?")
    block = metrics_block([z, a])
    assert block == metrics_block([a, z])  # stable order, independent of input order
    assert block.startswith("## Метрики")
    assert block.index("### alpha") < block.index("### zeta")
    assert 'Параметры: {"options": ["да", "нет"]}' in block  # ensure_ascii=False
    assert "Тип: boolean" in block and "Инструкция: Это прогноз?" in block
    assert "`metrics`" in block and "не включай" in block


# ---- save_values ----


def test_save_values_saves_valid_and_drops_invalid(db, caplog):
    ch = _channel(db, 9711)
    post = _post(db, ch)
    tone = _metric(db, code="tone_a", status="active")
    _metric(db, code="flag_a", type_="boolean", status="active")
    _metric(db, code="draft_a", type_="boolean", status="draft")
    with caplog.at_level(logging.WARNING, logger="core.metrics.store"):
        n = save_values(
            db,
            post,
            {"tone_a": 4.0, "flag_a": "yes", "draft_a": True, "ghost": 1},
            extraction_id=None,
        )
    assert n == 1
    assert _values(db, post) == {(tone.id, 1): 4}  # 4.0 normalized to int
    text = caplog.text
    assert "flag_a" in text and "draft_a" in text and "ghost" in text


def test_save_values_scope_and_empty(db):
    ch = _channel(db, 9712, role_main="Блогер")
    post = _post(db, ch)
    _metric(
        db,
        code="only_analysts",
        type_="boolean",
        status="active",
        applies_to={"roles": ["Аналитик"]},
    )
    assert save_values(db, post, {"only_analysts": True}, None) == 0
    assert save_values(db, post, {}, None) == 0
    assert save_values(db, post, ["x"], None) == 0  # not an object
    assert _values(db, post) == {}


def test_save_values_upsert_and_versions(db):
    ch = _channel(db, 9713)
    post = _post(db, ch)
    m = _metric(db, code="tone_b", status="active")
    assert save_values(db, post, {"tone_b": 2}, None) == 1
    assert save_values(db, post, {"tone_b": 5}, None) == 1  # same version -> overwrite
    assert _values(db, post) == {(m.id, 1): 5}

    update_metric(db, m, instruction="Новая инструкция")
    assert save_values(db, post, {"tone_b": 3}, None) == 1  # new version -> new row, old kept
    assert _values(db, post) == {(m.id, 1): 5, (m.id, 2): 3}


def test_save_values_explicit_metrics_allows_inactive(db):
    ch = _channel(db, 9714)
    post = _post(db, ch)
    m = _metric(db, code="tone_c", status="off")
    assert save_values(db, post, {"tone_c": 3}, None) == 0
    assert save_values(db, post, {"tone_c": 3}, None, metrics=[m]) == 1
    assert _values(db, post) == {(m.id, 1): 3}


def test_save_values_stores_extraction_id_and_updates_it(db):
    ch = _channel(db, 9715)
    post = _post(db, ch)
    m = _metric(db, code="tone_d", status="active")
    db.add(PromptSnapshot(hash="h-metric-store", text="p"))
    db.flush()
    ex1 = Extraction(
        post_id=post.id, snapshot_hash="h-metric-store", model="m", data={}, is_current=False
    )
    ex2 = Extraction(post_id=post.id, snapshot_hash="h-metric-store", model="m", data={})
    db.add_all([ex1, ex2])
    db.flush()
    save_values(db, post, {"tone_d": 1}, ex1.id)
    save_values(db, post, {"tone_d": 2}, ex2.id)
    row = db.scalar(select(MetricValue).where(MetricValue.metric_id == m.id))
    assert (row.value, row.extraction_id) == (2, ex2.id)
