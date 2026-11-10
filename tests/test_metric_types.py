from types import SimpleNamespace

import pytest

from core.metrics.types import applies, validate_applies_to, validate_params, validate_value


def metric(type_, params=None, applies_to=None):
    return SimpleNamespace(type=type_, params=params or {}, applies_to=applies_to)


def channel(id_=1, role_main=None, role_extra=None):
    return SimpleNamespace(id=id_, role_main=role_main, role_extra=role_extra)


# ---- validate_params ----


def test_params_unknown_type_and_non_dict():
    with pytest.raises(ValueError):
        validate_params("float", {})
    with pytest.raises(ValueError):
        validate_params("number", [1])
    assert validate_params("boolean", None) == {}


def test_params_number():
    assert validate_params("number", {}) == {}
    assert validate_params("number", {"min": 0, "max": 1.5}) == {"min": 0, "max": 1.5}
    assert validate_params("number", {"min": None, "max": 3}) == {"max": 3}
    assert validate_params("number", {"min": 2, "max": 2}) == {"min": 2, "max": 2}
    for bad in ({"min": 5, "max": 1}, {"min": "1"}, {"max": True}, {"min": float("nan")}, {"x": 1}):
        with pytest.raises(ValueError):
            validate_params("number", bad)


def test_params_scale():
    assert validate_params("scale", {"min": -2, "max": 2}) == {"min": -2, "max": 2}
    for bad in (
        {},
        {"min": -2},
        {"max": 2},
        {"min": 1, "max": 1},
        {"min": 3, "max": 1},
        {"min": 0.5, "max": 2},
        {"min": 0, "max": 2.0},
        {"min": True, "max": 2},
    ):
        with pytest.raises(ValueError):
            validate_params("scale", bad)


def test_params_choice():
    assert validate_params("choice", {"options": [" a ", "b"]}) == {"options": ["a", "b"]}
    for bad in (
        {},
        {"options": []},
        {"options": "a"},
        {"options": ["a", "a"]},
        {"options": ["a", ""]},
        {"options": ["a", 1]},
        {"options": ["x" * 101]},
        {"options": [str(i) for i in range(21)]},
    ):
        with pytest.raises(ValueError):
            validate_params("choice", bad)


@pytest.mark.parametrize("type_", ["boolean", "text", "list"])
def test_params_no_params_types(type_):
    assert validate_params(type_, {}) == {}
    with pytest.raises(ValueError):
        validate_params(type_, {"min": 1})


# ---- validate_value ----


def test_value_none_rejected_for_all_types():
    for m in (
        metric("number"),
        metric("scale", {"min": 0, "max": 1}),
        metric("boolean"),
        metric("choice", {"options": ["a"]}),
        metric("text"),
        metric("list"),
    ):
        with pytest.raises(ValueError):
            validate_value(m, None)


def test_value_number():
    m = metric("number", {"min": 0, "max": 10})
    assert validate_value(m, 0) == 0
    assert validate_value(m, 10) == 10
    assert validate_value(m, 2.5) == 2.5
    for bad in (-0.01, 10.01, "5", True, float("inf"), [1]):
        with pytest.raises(ValueError):
            validate_value(m, bad)
    free = metric("number")
    assert validate_value(free, -1e9) == -1e9
    only_min = metric("number", {"min": 1})
    with pytest.raises(ValueError):
        validate_value(only_min, 0)
    assert validate_value(only_min, 10**9) == 10**9


def test_value_scale_integers_only():
    m = metric("scale", {"min": -2, "max": 2})
    for ok in (-2, -1, 0, 1, 2):
        assert validate_value(m, ok) == ok
    assert validate_value(m, 1.0) == 1
    assert isinstance(validate_value(m, 1.0), int)
    for bad in (-3, 3, 1.5, "1", True, False):
        with pytest.raises(ValueError):
            validate_value(m, bad)


def test_value_boolean():
    m = metric("boolean")
    assert validate_value(m, True) is True
    assert validate_value(m, False) is False
    for bad in (1, 0, "true", "yes"):
        with pytest.raises(ValueError):
            validate_value(m, bad)


def test_value_choice():
    m = metric("choice", {"options": ["факты", "мнение"]})
    assert validate_value(m, "факты") == "факты"
    assert validate_value(m, " мнение ") == "мнение"
    for bad in ("эмоции", "", "Факты", 1, ["факты"]):
        with pytest.raises(ValueError):
            validate_value(m, bad)


def test_value_text():
    m = metric("text")
    assert validate_value(m, " привет ") == "привет"
    assert validate_value(m, "x" * 200) == "x" * 200
    for bad in ("x" * 201, "", "   ", 5, ["a"]):
        with pytest.raises(ValueError):
            validate_value(m, bad)


def test_value_list():
    m = metric("list")
    assert validate_value(m, [" a ", "b"]) == ["a", "b"]
    assert validate_value(m, ["x"] * 10) == ["x"] * 10
    assert validate_value(m, ["x" * 100]) == ["x" * 100]
    for bad in (["x"] * 11, ["x" * 101], [], [""], ["  "], [1], "a", {"a": 1}, ["a", None]):
        with pytest.raises(ValueError):
            validate_value(m, bad)


def test_value_unknown_type():
    with pytest.raises(ValueError):
        validate_value(metric("weird"), 1)


# ---- applies_to ----


def test_validate_applies_to():
    assert validate_applies_to({"all": True}) == {"all": True}
    assert validate_applies_to({"roles": [" Аналитик ", "Аналитик", "Эксперт"]}) == {
        "roles": ["Аналитик", "Эксперт"]
    }
    assert validate_applies_to({"channel_ids": [1, 2, 1]}) == {"channel_ids": [1, 2]}
    for bad in (
        None,
        [],
        {},
        {"all": False},
        {"all": True, "roles": ["a"]},
        {"foo": 1},
        {"roles": []},
        {"roles": "a"},
        {"roles": [""]},
        {"roles": [1]},
        {"channel_ids": []},
        {"channel_ids": ["1"]},
        {"channel_ids": [True]},
        {"channel_ids": [1.5]},
    ):
        with pytest.raises(ValueError):
            validate_applies_to(bad)


def test_applies_all():
    assert applies(metric("boolean", applies_to={"all": True}), channel())
    assert applies(metric("boolean", applies_to=None), channel())


def test_applies_roles_main_and_extra():
    m = metric("boolean", applies_to={"roles": ["Аналитик"]})
    assert applies(m, channel(role_main="Аналитик"))
    assert applies(m, channel(role_main="Новости", role_extra="Аналитик"))
    assert not applies(m, channel(role_main="Новости", role_extra="Эксперт"))
    assert not applies(m, channel())


def test_applies_channel_ids():
    m = metric("boolean", applies_to={"channel_ids": [1, 2]})
    assert applies(m, channel(id_=2))
    assert not applies(m, channel(id_=3))


def test_applies_broken_scope_is_false():
    assert not applies(metric("boolean", applies_to={"roles": "x"}), channel(role_main="x"))
    assert not applies(metric("boolean", applies_to={}), channel())
