import copy
import datetime as dt
import hashlib
import json

import pytest

from core.extraction.schema import (
    CLAIM_KINDS,
    ExtractionSchemaError,
    clean_post,
    parse_batch,
    schema_description,
    validate_extraction,
)
from core.topics import DEFAULT_TOPICS, topic_codes

CODES = topic_codes(DEFAULT_TOPICS)

VALID_POST = {
    "post_id": 123,
    "skip": False,
    "skip_reason": None,
    "summary": "ОПЕК+ сократит добычу",
    "topics": ["energy_commodities"],
    "countries": ["RU", "EU"],
    "entities": ["ОПЕК+"],
    "events": [
        {
            "who": "ОПЕК+",
            "action": "сократит добычу",
            "whom": None,
            "place": None,
            "event_date": "2026-11-08",
            "quote": "ОПЕК+ сократит добычу",
        }
    ],
    "claims": [
        {
            "id": "c1",
            "kind": "forecast",
            "text": "Нефть подорожает",
            "quote": "нефть подорожает",
            "because": ["c2"],
            "source_cited": None,
            "confidence": 4,
            "hedge": "скорее всего",
            "forecast": {
                "deadline_text": "к весне",
                "deadline": "2027-05-31",
                "criterion": "цена Brent",
            },
        },
        {"id": "c2", "kind": "fact", "text": "Добыча сокращена", "quote": "добыча сокращена"},
    ],
    "numbers": [
        {
            "metric": "добыча",
            "country": "RU",
            "period": "2026-10",
            "value": 16.5,
            "unit": "%",
            "cited_source": "",
            "quote": "16,5%",
        }
    ],
    "metrics": {"tone": 3},
}


def _post(**changes):
    post = copy.deepcopy(VALID_POST)
    post.update(changes)
    return post


def _one(post, expected=123):
    """Parse a single post: returns (ParsedBatch, its item or None)."""
    parsed = parse_batch({"posts": [post]}, {expected}, CODES)
    return parsed, (parsed.items[0] if parsed.items else None)


def _claim(**changes):
    claim = {"id": "c1", "kind": "fact", "text": "x"}
    claim.update(changes)
    return claim


def test_valid_response():
    parsed = parse_batch({"posts": [VALID_POST]}, {123}, CODES)
    assert parsed.missing == [] and parsed.warnings == {}
    assert len(parsed.items) == 1
    item = parsed.items[0]
    assert item.post_id == 123
    assert item.topics == ["energy_commodities"]
    assert item.events[0].event_date == dt.date(2026, 11, 8)
    assert item.claims[0].forecast.deadline == dt.date(2027, 5, 31)
    assert item.metrics == {"tone": 3}


def test_model_dump_is_json_ready():
    item = parse_batch({"posts": [VALID_POST]}, [123], CODES).items[0]
    dumped = item.model_dump(mode="json")
    json.dumps(dumped)  # must be serializable for JSONB
    assert dumped["events"][0]["event_date"] == "2026-11-08"
    assert dumped["claims"][0]["forecast"]["deadline"] == "2027-05-31"


def test_minimal_and_skip_post():
    parsed = parse_batch(
        {"posts": [{"post_id": 1, "skip": True, "skip_reason": "реклама"}]}, {1}, CODES
    )
    assert parsed.items[0].skip is True
    assert parsed.items[0].topics == [] and parsed.items[0].metrics == {}


def test_null_lists_become_empty():
    item = parse_batch(
        {"posts": [{"post_id": 1, "topics": None, "claims": None, "metrics": None}]}, {1}, CODES
    ).items[0]
    assert item.topics == [] and item.claims == [] and item.metrics == {}


def test_extra_fields_ignored():
    item = _one(_post(unknown="x"))[1]
    assert not hasattr(item, "unknown")
    assert "unknown" not in item.model_dump()


# ---- clean_post: countries ----


def test_countries_normalized():
    parsed, item = _one(_post(countries=["gb", " UK ", "ru", "EU"]))
    assert item.countries == ["GB", "GB", "RU", "EU"]
    assert parsed.warnings == {}


def test_bad_country_dropped_with_warning():
    parsed, item = _one(_post(countries=["RU", "Britain", "R1", "", 5]))
    assert item.countries == ["RU"]
    assert len(parsed.warnings[123]) == 4
    assert 'страна "Britain" — неверный код, отброшена' in parsed.warnings[123]


def test_number_country_normalized_or_nulled():
    post = _post(
        numbers=[
            {"metric": "a", "country": "uk", "value": 1},
            {"metric": "b", "country": "usa", "value": 2},
            {"metric": "c", "country": None, "value": 3},
        ]
    )
    parsed, item = _one(post)
    assert [n.country for n in item.numbers] == ["GB", None, None]
    assert parsed.warnings[123] == ['страна "usa" — неверный код, отброшена']


# ---- clean_post: topics and claims ----


def test_topic_outside_taxonomy_dropped_with_warning():
    parsed, item = _one(_post(topics=["cats", "politics"]))
    assert item.topics == ["politics"]
    assert parsed.warnings[123] == ['тема "cats" не из списка — отброшена']


def test_bad_claim_dropped_other_items_kept():
    post = _post(
        claims=[
            _claim(id="c1", kind="claim"),
            {"id": "c2", "kind": "fact", "text": "ok", "quote": "q"},
            {"kind": "fact", "text": "no id"},
            {"id": "c4", "kind": "fact"},
            "garbage",
        ]
    )
    parsed, item = _one(post)
    assert [c.id for c in item.claims] == ["c2"]
    assert item.summary == "ОПЕК+ сократит добычу"
    assert item.events and item.numbers  # the rest of the post is intact
    assert 'утверждение c1 неизвестного вида "claim" — отброшено' in parsed.warnings[123]
    assert len(parsed.warnings[123]) == 4


# ---- clean_post: confidence ----


@pytest.mark.parametrize("value, expected", [(7, 6), (100, 6), (-1, 0), (0, 0), (6, 6), (3.0, 3)])
def test_confidence_clamped(value, expected):
    item = _one(_post(claims=[_claim(confidence=value)]))[1]
    assert item.claims[0].confidence == expected


def test_confidence_clamp_warns():
    parsed, item = _one(_post(claims=[_claim(confidence=7)]))
    assert item.claims[0].confidence == 6
    assert len(parsed.warnings[123]) == 1


@pytest.mark.parametrize("value", ["high", 3.5, True, [1]])
def test_non_integer_confidence_becomes_null(value):
    parsed, item = _one(_post(claims=[_claim(confidence=value)]))
    assert item.claims[0].confidence is None
    assert len(parsed.warnings[123]) == 1


def test_forecast_without_confidence_gets_4():
    parsed, item = _one(_post(claims=[_claim(id="c2", kind="forecast")]))
    assert item.claims[0].confidence == 4
    assert parsed.warnings[123] == ["у прогноза c2 не было уверенности — поставлено 4"]


def test_forecast_with_garbage_confidence_gets_4():
    item = _one(_post(claims=[_claim(kind="forecast", confidence="high")]))[1]
    assert item.claims[0].confidence == 4


# ---- clean_post: dates ----


@pytest.mark.parametrize("value", ["08.11.2026", "завтра", "2026-13-45", 5.5])
def test_bad_dates_become_null(value):
    post = _post(events=[{"who": "a", "action": "b", "event_date": value}])
    parsed, item = _one(post)
    assert item.events[0].event_date is None
    assert len(parsed.warnings[123]) == 1
    claim = _claim(kind="forecast", confidence=4, forecast={"deadline": value})
    parsed, item = _one(_post(claims=[claim]))
    assert item.claims[0].forecast.deadline is None
    assert len(parsed.warnings[123]) == 1


def test_good_and_blank_dates_untouched():
    post = _post(events=[{"who": "a", "action": "b", "event_date": ""}])
    parsed, item = _one(post)
    assert item.events[0].event_date is None
    assert parsed.warnings == {}
    parsed, item = _one(VALID_POST)
    assert item.events[0].event_date == dt.date(2026, 11, 8)


def test_clean_post_does_not_mutate_input():
    raw = _post(countries=["uk"], topics=["cats"])
    snapshot = copy.deepcopy(raw)
    cleaned, warnings = clean_post(raw, CODES)
    assert raw == snapshot
    assert cleaned["countries"] == ["GB"] and cleaned["topics"] == []
    assert len(warnings) == 1


# ---- what still goes to missing ----


def test_unrepairable_element_goes_to_missing_without_exception():
    parsed = parse_batch({"posts": [_post(metrics=["tone"])]}, {123}, CODES)
    assert parsed.items == [] and parsed.missing == [123]
    assert parsed.warnings == {}


def test_bad_item_does_not_spoil_the_batch():
    posts = [_post(post_id=i) for i in range(1, 9)]
    posts[3] = _post(post_id=4, metrics=["tone"])  # not repairable
    posts[5] = _post(post_id=6, claims=[_claim(kind="claim")], topics=["cats"])  # repairable
    parsed = parse_batch({"posts": posts}, set(range(1, 9)), CODES)
    assert [i.post_id for i in parsed.items] == [1, 2, 3, 5, 6, 7, 8]
    assert parsed.missing == [4]
    assert set(parsed.warnings) == {6}


def test_eight_posts_with_one_dirty_element_all_accepted():
    posts = [_post(post_id=i) for i in range(1, 9)]
    posts[2]["claims"].append(_claim(id="c9", kind="guess"))
    parsed = parse_batch({"posts": posts}, list(range(1, 9)), CODES)
    assert len(parsed.items) == 8 and parsed.missing == []
    assert list(parsed.warnings) == [3]


def test_missing_post_id_in_response():
    parsed = parse_batch({"posts": [VALID_POST]}, {123, 124}, CODES)
    assert [i.post_id for i in parsed.items] == [123]
    assert parsed.missing == [124]


def test_missing_keeps_order_of_list_and_sorts_set():
    assert parse_batch({"posts": []}, [30, 10, 20], CODES).missing == [30, 10, 20]
    assert parse_batch({"posts": []}, {30, 10, 20}, CODES).missing == [10, 20, 30]


def test_extra_post_id_in_response_is_ignored(caplog):
    with caplog.at_level("WARNING"):
        parsed = parse_batch({"posts": [VALID_POST, _post(post_id=999)]}, {123}, CODES)
    assert [i.post_id for i in parsed.items] == [123]
    assert parsed.missing == []
    assert "999" in caplog.text


def test_duplicate_post_id_keeps_first():
    parsed = parse_batch(
        {"posts": [_post(summary="первый"), _post(summary="второй")]}, {123}, CODES
    )
    assert [i.summary for i in parsed.items] == ["первый"]


@pytest.mark.parametrize("bad", ["x", 5, None, {"summary": "no id"}, {"post_id": "123"}])
def test_bad_element_is_skipped(bad):
    parsed = parse_batch({"posts": [bad, _post()]}, {123}, CODES)
    assert [i.post_id for i in parsed.items] == [123]


def test_item_without_post_id_is_skipped():
    post = _post()
    del post["post_id"]
    parsed = parse_batch({"posts": [post]}, {123}, CODES)
    assert parsed.items == [] and parsed.missing == [123]


@pytest.mark.parametrize("data", [{}, {"posts": "x"}, [], None, {"posts": None}])
def test_bad_structure(data):
    with pytest.raises(ExtractionSchemaError):
        parse_batch(data, {1}, CODES)


def test_expected_ids_as_list():
    assert len(parse_batch({"posts": [VALID_POST]}, [123], CODES).items) == 1


# ---- validate_extraction ----


def test_validate_extraction_valid_json_ready():
    data, warnings = validate_extraction(copy.deepcopy(VALID_POST), 123, CODES)
    assert warnings == []
    json.dumps(data)
    assert data["post_id"] == 123
    assert data["events"][0]["event_date"] == "2026-11-08"
    assert data["claims"][0]["forecast"]["deadline"] == "2027-05-31"


def test_validate_extraction_substitutes_post_id():
    post = _post()
    del post["post_id"]
    assert validate_extraction(post, 7, CODES)[0]["post_id"] == 7
    assert validate_extraction(_post(post_id=1), 7, CODES)[0]["post_id"] == 7


def test_validate_extraction_foreign_topic_dropped_with_warning():
    data, warnings = validate_extraction(_post(topics=["energy_commodities", "sport"]), 123, CODES)
    assert data["topics"] == ["energy_commodities"]
    assert len(warnings) == 1 and "sport" in warnings[0]


def test_validate_extraction_does_not_mutate_input():
    post = _post(topics=["sport"])
    before = copy.deepcopy(post)
    validate_extraction(post, 123, CODES)
    assert post == before


def test_validate_extraction_bad_structure_raises_russian():
    with pytest.raises(ExtractionSchemaError) as err:
        validate_extraction(_post(events="не список"), 123, CODES)
    assert str(err.value).startswith("Пост 123: поле events")


def test_validate_extraction_not_an_object():
    with pytest.raises(ExtractionSchemaError, match="объектом"):
        validate_extraction([1, 2], 123, CODES)


def test_schema_description_deterministic_and_complete():
    text = schema_description(DEFAULT_TOPICS, 2)
    assert text == schema_description(DEFAULT_TOPICS, 2)
    for topic in CODES:
        assert topic in text
    for kind in CLAIM_KINDS:
        assert kind in text
    assert "JSON" in text
    assert "от 0 до 6" in text
    assert "ГГГГ-ММ-ДД" in text
    assert "forecast" in text


def test_schema_description_hash_unchanged():
    # sha256 computed before the soft-validation change (P3, 1.3): the prompt text must not change
    digest = hashlib.sha256(schema_description(DEFAULT_TOPICS, 2).encode()).hexdigest()
    assert digest == "179692d53e3b3cc336d23a66445a31e54ec971bfdaf2c2e9af755bbd04214cf2"


# ---- topics from the `topics` setting ----

CUSTOM_TOPICS = [
    {"code": "politics", "title": "Политика", "hint": ""},
    {"code": "ai_tech", "title": "ИИ и технологии", "hint": "модели, чипы"},
]


def test_added_topic_passes_and_missing_one_is_dropped():
    codes = topic_codes(CUSTOM_TOPICS)
    parsed = parse_batch(
        {"posts": [_post(topics=["ai_tech", "politics", "war_security"])]}, {123}, codes
    )
    assert parsed.items[0].topics == ["ai_tech", "politics"]
    assert parsed.warnings[123] == ['тема "war_security" не из списка — отброшена']


def test_validate_extraction_uses_given_topics():
    data, warnings = validate_extraction(_post(topics=["ai_tech"]), 123, ("ai_tech",))
    assert data["topics"] == ["ai_tech"] and warnings == []
    data, warnings = validate_extraction(_post(topics=["ai_tech"]), 123, CODES)
    assert data["topics"] == [] and len(warnings) == 1


def test_schema_description_names_only_current_topics():
    text = schema_description(CUSTOM_TOPICS, 2)
    assert "только из: politics, ai_tech." in text
    assert "war_security" not in text


def test_schema_description_below_v3_does_not_depend_on_version():
    assert schema_description(DEFAULT_TOPICS, 1) == schema_description(DEFAULT_TOPICS, 2)


# ---- v3 fields: origin, forecast.condition, numbers[].indicator ----


def test_old_extraction_without_v3_fields_is_valid():
    parsed, item = _one(_post())
    assert item is not None and parsed.warnings == {}
    assert item.claims[0].origin is None
    assert item.claims[0].forecast.condition is None
    assert item.numbers[0].indicator is None


def test_v3_fields_are_kept():
    claim = _claim(
        kind="forecast",
        confidence=3,
        origin="anonymous_source",
        forecast={"condition": "если ставка вырастет"},
    )
    number = {"metric": "ставка", "value": 5, "indicator": "key_rate", "quote": "5%"}
    parsed = parse_batch(
        {"posts": [_post(claims=[claim], numbers=[number])]}, {123}, CODES, indicators=["key_rate"]
    )
    item = parsed.items[0]
    assert parsed.warnings == {}
    assert item.claims[0].origin == "anonymous_source"
    assert item.claims[0].forecast.condition == "если ставка вырастет"
    assert item.numbers[0].indicator == "key_rate"


def test_unknown_origin_becomes_null_with_warning():
    parsed, item = _one(_post(claims=[_claim(origin="insider")]))
    assert item.claims[0].origin is None
    assert len(parsed.warnings[123]) == 1 and "insider" in parsed.warnings[123][0]


@pytest.mark.parametrize("origin", ["own", "named_source", "anonymous_source", "rumor", None])
def test_known_origin_kept(origin):
    parsed, item = _one(_post(claims=[_claim(origin=origin)]))
    assert item.claims[0].origin == origin and parsed.warnings == {}


def test_bad_condition_becomes_null_with_warning():
    claim = _claim(kind="forecast", confidence=3, forecast={"condition": ["a"]})
    parsed, item = _one(_post(claims=[claim]))
    assert item.claims[0].forecast.condition is None
    assert len(parsed.warnings[123]) == 1


def test_indicator_not_in_list_becomes_null():
    number = {"metric": "m", "indicator": "x"}
    parsed = parse_batch({"posts": [_post(numbers=[number])]}, {123}, CODES, indicators=["y"])
    assert parsed.items[0].numbers[0].indicator is None
    assert len(parsed.warnings[123]) == 1 and '"x"' in parsed.warnings[123][0]


def test_indicator_without_indicators_list_becomes_null():
    parsed, item = _one(_post(numbers=[{"metric": "m", "indicator": "x"}]))
    assert item.numbers[0].indicator is None and len(parsed.warnings[123]) == 1


def test_validate_extraction_cleans_v3_fields():
    data, warnings = validate_extraction(_post(claims=[_claim(origin="insider")]), 123, CODES)
    assert data["claims"][0]["origin"] is None and len(warnings) == 1


def test_reused_from_does_not_break_validation():
    parsed, item = _one(_post(reused_from={"post_id": 1, "extraction_id": 2}))
    assert item is not None and parsed.warnings == {}


def test_schema_description_v3_describes_new_fields_and_topic_hints():
    text = schema_description(CUSTOM_TOPICS, 3)
    for needle in ("origin", "condition", "indicator", "anonymous_source", "rumor", "named_source"):
        assert needle in text
    assert "kind = forecast" in text
    assert "ai_tech — ИИ и технологии: модели, чипы" in text
    assert "politics — Политика\n" in text  # empty hint: no colon
    assert "только из: politics" not in text
    assert text == schema_description(CUSTOM_TOPICS, 3) == schema_description(CUSTOM_TOPICS, 4)


def test_schema_description_below_v3_has_no_v3_fields():
    text = schema_description(DEFAULT_TOPICS, 2)
    assert "origin" not in text and "condition" not in text and "indicator" not in text
