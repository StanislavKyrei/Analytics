"""Metric types: validation of params, values and the "where to count" scope.

A metric value is never empty: "no value" is expressed by the key being absent
from the model answer, so None / empty string / empty list are rejected here.
"""

import math
from typing import Any

from core.db.models import METRIC_TYPES

TEXT_MAX_LEN = 200
LIST_MAX_ITEMS = 10
LIST_ITEM_MAX_LEN = 100
CHOICE_MAX_OPTIONS = 20
OPTION_MAX_LEN = 100

APPLIES_KEYS = ("all", "roles", "channel_ids")


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _fmt(x: int | float) -> str:
    return str(int(x)) if float(x).is_integer() else str(x)


def validate_params(type_: str, params: Any) -> dict:
    """Check params for a metric type; return a normalized copy (ValueError otherwise)."""
    if type_ not in METRIC_TYPES:
        raise ValueError(f"Неизвестный тип метрики: {type_!r}")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise ValueError("Параметры должны быть объектом JSON")

    allowed = {
        "number": {"min", "max"},
        "scale": {"min", "max"},
        "choice": {"options"},
    }.get(type_, set())
    extra = sorted(set(params) - allowed)
    if extra:
        raise ValueError(f"Лишние параметры для типа {type_}: {', '.join(map(str, extra))}")

    if type_ == "number":
        out: dict = {}
        for key in ("min", "max"):
            if params.get(key) is None:
                continue
            if not _is_number(params[key]):
                raise ValueError(f"Параметр {key} должен быть числом")
            out[key] = params[key]
        if "min" in out and "max" in out and out["min"] > out["max"]:
            raise ValueError("min не может быть больше max")
        return out

    if type_ == "scale":
        for key in ("min", "max"):
            if key not in params or params[key] is None:
                raise ValueError(f"Для шкалы нужен параметр {key}")
            if not _is_int(params[key]):
                raise ValueError(f"Параметр {key} должен быть целым числом")
        if params["min"] >= params["max"]:
            raise ValueError("Для шкалы min должен быть меньше max")
        return {"min": params["min"], "max": params["max"]}

    if type_ == "choice":
        options = params.get("options")
        if not isinstance(options, list) or not options:
            raise ValueError("Для выбора нужен непустой список options")
        if len(options) > CHOICE_MAX_OPTIONS:
            raise ValueError(f"В options не больше {CHOICE_MAX_OPTIONS} вариантов")
        clean: list[str] = []
        for option in options:
            if not isinstance(option, str) or not option.strip():
                raise ValueError("Каждый вариант в options — непустая строка")
            option = option.strip()
            if len(option) > OPTION_MAX_LEN:
                raise ValueError(f"Вариант длиннее {OPTION_MAX_LEN} символов")
            if option in clean:
                raise ValueError(f"Вариант повторяется: {option}")
            clean.append(option)
        return {"options": clean}

    # boolean, text, list take no params
    return {}


def validate_value(metric: Any, value: Any) -> Any:
    """Check a value against metric.type / metric.params; return the normalized value."""
    type_ = metric.type
    params = metric.params or {}

    if value is None:
        raise ValueError("Пустое значение не допускается")

    if type_ == "number":
        if not _is_number(value):
            raise ValueError("Ожидалось число")
        if params.get("min") is not None and value < params["min"]:
            raise ValueError(f"Значение меньше минимума {_fmt(params['min'])}")
        if params.get("max") is not None and value > params["max"]:
            raise ValueError(f"Значение больше максимума {_fmt(params['max'])}")
        return value

    if type_ == "scale":
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        if not _is_int(value):
            raise ValueError("Для шкалы ожидалось целое число")
        if not params["min"] <= value <= params["max"]:
            raise ValueError(f"Значение вне шкалы {params['min']}..{params['max']}")
        return value

    if type_ == "boolean":
        if not isinstance(value, bool):
            raise ValueError("Ожидалось true или false")
        return value

    if type_ == "choice":
        if not isinstance(value, str):
            raise ValueError("Ожидалась строка из списка вариантов")
        value = value.strip()
        if value not in params["options"]:
            raise ValueError(f"Значение {value!r} не входит в список вариантов")
        return value

    if type_ == "text":
        if not isinstance(value, str):
            raise ValueError("Ожидалась строка")
        value = value.strip()
        if not value:
            raise ValueError("Пустой текст не допускается")
        if len(value) > TEXT_MAX_LEN:
            raise ValueError(f"Текст длиннее {TEXT_MAX_LEN} символов")
        return value

    if type_ == "list":
        if not isinstance(value, list):
            raise ValueError("Ожидался список строк")
        if not value:
            raise ValueError("Пустой список не допускается")
        if len(value) > LIST_MAX_ITEMS:
            raise ValueError(f"В списке больше {LIST_MAX_ITEMS} элементов")
        items: list[str] = []
        for item in value:
            if not isinstance(item, str):
                raise ValueError("Элементы списка должны быть строками")
            item = item.strip()
            if not item:
                raise ValueError("Пустая строка в списке не допускается")
            if len(item) > LIST_ITEM_MAX_LEN:
                raise ValueError(f"Строка длиннее {LIST_ITEM_MAX_LEN} символов")
            items.append(item)
        return items

    raise ValueError(f"Неизвестный тип метрики: {type_!r}")


def validate_applies_to(applies_to: Any) -> dict:
    """Check the "where to count" structure; return a normalized copy (ValueError otherwise)."""
    if not isinstance(applies_to, dict):
        raise ValueError("«Где считать» должно быть объектом JSON")
    if len(applies_to) != 1 or next(iter(applies_to)) not in APPLIES_KEYS:
        raise ValueError("Нужен ровно один ключ: all, roles или channel_ids")
    key, val = next(iter(applies_to.items()))

    if key == "all":
        if val is not True:
            raise ValueError("Значение all должно быть true")
        return {"all": True}

    if key == "roles":
        if not isinstance(val, list) or not val:
            raise ValueError("roles — непустой список ролей")
        roles: list[str] = []
        for role in val:
            if not isinstance(role, str) or not role.strip():
                raise ValueError("Роль — непустая строка")
            role = role.strip()
            if role not in roles:
                roles.append(role)
        return {"roles": roles}

    if not isinstance(val, list) or not val:
        raise ValueError("channel_ids — непустой список id каналов")
    ids: list[int] = []
    for cid in val:
        if not _is_int(cid):
            raise ValueError("id канала — целое число")
        if cid not in ids:
            ids.append(cid)
    return {"channel_ids": ids}


def applies(metric: Any, channel: Any) -> bool:
    """True if the metric is counted for the channel (role_main or role_extra matches)."""
    scope = metric.applies_to
    if scope is None:
        scope = {"all": True}
    try:
        scope = validate_applies_to(scope)
    except ValueError:
        return False
    if "all" in scope:
        return True
    if "roles" in scope:
        return channel.role_main in scope["roles"] or channel.role_extra in scope["roles"]
    return channel.id in scope["channel_ids"]
