import copy
import datetime as dt
import json

import pytest

from core.extraction.schema import (
    CLAIM_KINDS,
    TOPICS,
    ExtractionSchemaError,
    parse_batch,
    schema_description,
)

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


def test_valid_response():
    items = parse_batch({"posts": [VALID_POST]}, {123})
    assert len(items) == 1
    item = items[0]
    assert item.post_id == 123
    assert item.topics == ["energy_commodities"]
    assert item.events[0].event_date == dt.date(2026, 11, 8)
    assert item.claims[0].forecast.deadline == dt.date(2027, 5, 31)
    assert item.metrics == {"tone": 3}


def test_model_dump_is_json_ready():
    item = parse_batch({"posts": [VALID_POST]}, [123])[0]
    dumped = item.model_dump(mode="json")
    json.dumps(dumped)  # must be serializable for JSONB
    assert dumped["events"][0]["event_date"] == "2026-11-08"
    assert dumped["claims"][0]["forecast"]["deadline"] == "2027-05-31"


def test_minimal_and_skip_post():
    items = parse_batch({"posts": [{"post_id": 1, "skip": True, "skip_reason": "реклама"}]}, {1})
    assert items[0].skip is True
    assert items[0].topics == [] and items[0].metrics == {}


def test_null_lists_become_empty():
    item = parse_batch(
        {"posts": [{"post_id": 1, "topics": None, "claims": None, "metrics": None}]}, {1}
    )[0]
    assert item.topics == [] and item.claims == [] and item.metrics == {}


def test_extra_fields_ignored():
    item = parse_batch({"posts": [_post(unknown="x")]}, {123})[0]
    assert not hasattr(item, "unknown")
    assert "unknown" not in item.model_dump()


def test_bad_topic():
    with pytest.raises(ExtractionSchemaError, match=r"Пост 123.*topics.*недопустимая тема 'cats'"):
        parse_batch({"posts": [_post(topics=["cats"])]}, {123})


@pytest.mark.parametrize("code", ["ru", "RUS", "R1", ""])
def test_bad_country(code):
    with pytest.raises(ExtractionSchemaError, match="countries"):
        parse_batch({"posts": [_post(countries=[code])]}, {123})


def test_bad_country_in_numbers():
    post = _post(numbers=[{"metric": "x", "country": "usa", "value": 1}])
    with pytest.raises(ExtractionSchemaError, match="numbers.0.country"):
        parse_batch({"posts": [post]}, {123})


def test_bad_claim_kind():
    post = _post(claims=[{"id": "c1", "kind": "guess", "text": "x"}])
    with pytest.raises(ExtractionSchemaError, match="недопустимый вид утверждения 'guess'"):
        parse_batch({"posts": [post]}, {123})


@pytest.mark.parametrize("value", [-1, 7, "high"])
def test_bad_confidence(value):
    post = _post(claims=[{"id": "c1", "kind": "fact", "text": "x", "confidence": value}])
    with pytest.raises(ExtractionSchemaError, match="claims.0.confidence"):
        parse_batch({"posts": [post]}, {123})


@pytest.mark.parametrize("value", [0, 6])
def test_confidence_bounds_ok(value):
    post = _post(claims=[{"id": "c1", "kind": "fact", "text": "x", "confidence": value}])
    assert parse_batch({"posts": [post]}, {123})[0].claims[0].confidence == value


def test_forecast_kind_requires_confidence():
    post = _post(claims=[{"id": "c1", "kind": "forecast", "text": "x"}])
    with pytest.raises(ExtractionSchemaError, match="confidence"):
        parse_batch({"posts": [post]}, {123})


def test_forecast_dropped_for_non_forecast_kind():
    claim = {
        "id": "c1",
        "kind": "opinion",
        "text": "x",
        "forecast": {"deadline_text": "к весне", "deadline": "2027-05-31", "criterion": "y"},
    }
    item = parse_batch({"posts": [_post(claims=[claim])]}, {123})[0]
    assert item.claims[0].forecast is None
    assert item.model_dump(mode="json")["claims"][0]["forecast"] is None


def test_forecast_kind_without_deadline():
    claim = {
        "id": "c1",
        "kind": "forecast",
        "text": "x",
        "confidence": 4,
        "forecast": {"deadline": None},
    }
    item = parse_batch({"posts": [_post(claims=[claim])]}, {123})[0]
    assert item.claims[0].forecast.deadline is None


@pytest.mark.parametrize("value", ["08.11.2026", "завтра", "2026-13-01"])
def test_bad_dates(value):
    post = _post(events=[{"who": "a", "action": "b", "event_date": value}])
    with pytest.raises(ExtractionSchemaError, match="events.0.event_date"):
        parse_batch({"posts": [post]}, {123})
    claim = {
        "id": "c1",
        "kind": "forecast",
        "text": "x",
        "confidence": 4,
        "forecast": {"deadline": value},
    }
    with pytest.raises(ExtractionSchemaError, match="claims.0.forecast.deadline"):
        parse_batch({"posts": [_post(claims=[claim])]}, {123})


def test_blank_date_is_null():
    post = _post(events=[{"who": "a", "action": "b", "event_date": ""}])
    assert parse_batch({"posts": [post]}, {123})[0].events[0].event_date is None


def test_missing_required_field():
    post = _post(claims=[{"id": "c1", "text": "x"}])
    with pytest.raises(ExtractionSchemaError, match=r"claims.0.kind: поле обязательно"):
        parse_batch({"posts": [post]}, {123})


def test_metrics_must_be_dict():
    with pytest.raises(ExtractionSchemaError, match="metrics"):
        parse_batch({"posts": [_post(metrics=["tone"])]}, {123})


def test_missing_post_id_in_response():
    with pytest.raises(ExtractionSchemaError, match="нет постов из запроса: 124"):
        parse_batch({"posts": [VALID_POST]}, {123, 124})


def test_extra_post_id_in_response():
    with pytest.raises(ExtractionSchemaError, match="не было в запросе: 999"):
        parse_batch({"posts": [VALID_POST, _post(post_id=999)]}, {123})


def test_duplicate_post_id():
    with pytest.raises(ExtractionSchemaError, match="больше одного раза"):
        parse_batch({"posts": [VALID_POST, VALID_POST]}, {123})


def test_item_without_post_id():
    post = _post()
    del post["post_id"]
    with pytest.raises(ExtractionSchemaError, match="post_id"):
        parse_batch({"posts": [post]}, {123})


@pytest.mark.parametrize("data", [{}, {"posts": "x"}, {"posts": [1]}, [], None])
def test_bad_structure(data):
    with pytest.raises(ExtractionSchemaError):
        parse_batch(data, {1})


def test_expected_ids_as_list():
    assert len(parse_batch({"posts": [VALID_POST]}, [123])) == 1


def test_schema_description_deterministic_and_complete():
    text = schema_description()
    assert text == schema_description()
    for topic in TOPICS:
        assert topic in text
    for kind in CLAIM_KINDS:
        assert kind in text
    assert "JSON" in text
    assert "от 0 до 6" in text
    assert "ГГГГ-ММ-ДД" in text
    assert "forecast" in text
