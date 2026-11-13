"""Admin "Модели LLM": providers (add, edit, key, enable, delete); the key is never shown."""

import re
from collections.abc import Iterator
from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from core.db.models import LlmModel, LlmProvider, LlmUsage
from core.db.settings import get_setting, set_setting
from core.llm_gateway import BudgetExceeded, LLMAuthError, LLMError, PeakHoursDeferred
from core.llm_gateway import registry as reg
from core.secrets_box import decrypt
from tests.test_llm_registry import (
    KEY,
    env_settings,
    new_model,
    new_provider,
    route,
    seed_model_id,
)
from web.app import app
from web.deps import get_app_settings, get_llm, get_session
from web.templating import MENU, MENU_GROUPS

HTMX = {"HX-Request": "true"}
NEW_KEY = "sk-brand-new-key-456"
ENV_KEY = "env-deepseek-key-789"


@pytest.fixture
def client(db: Session, monkeypatch) -> Iterator[TestClient]:
    monkeypatch.setattr("web.templating.session_factory", lambda: nullcontext(db))
    app.dependency_overrides[get_session] = lambda: db
    app.dependency_overrides[get_app_settings] = lambda: env_settings()
    yield TestClient(app, follow_redirects=False)
    app.dependency_overrides.clear()


def by_name(db: Session, name: str) -> LlmProvider:
    return db.scalars(select(LlmProvider).where(LlmProvider.name == name)).one()


def add(client: TestClient, **over):
    data = {
        "name": "OpenRouter",
        "kind": "openai_compat",
        "base_url": "https://openrouter.ai/api/v1",
        "api_key": KEY,
    }
    data.update(over)
    return client.post("/llm/providers", data=data)


def assert_no_key(text: str, *keys: str) -> None:
    for key in keys or (KEY, NEW_KEY, ENV_KEY):
        assert key not in text
    for tag in re.findall(r"<input[^>]*type=\"password\"[^>]*>", text):
        assert "value=" not in tag
        assert 'autocomplete="off"' in tag


# --- page ----------------------------------------------------------------------------------------


def test_menu_has_llm_next_to_settings():
    assert ("/llm", "Модели LLM") in MENU
    for _, paths in MENU_GROUPS:
        if "/settings" in paths:
            assert "/llm" in paths


def test_page_shows_seed_provider_and_three_cards(client):
    response = client.get("/llm")

    assert response.status_code == 200
    html = response.text
    assert "DeepSeek" in html
    assert "https://api.deepseek.com" in html
    assert 'id="llm-providers"' in html
    assert 'id="llm-models"' in html
    assert 'id="llm-routes"' in html
    assert "Провайдеров нет." not in html


def test_key_states(client, db):
    # seed DeepSeek: no key in the database, no key in the environment
    assert "нет</span>" in client.get("/llm").text
    # the environment key is used by `deepseek` only, and it is not printed
    app.dependency_overrides[get_app_settings] = lambda: env_settings(ENV_KEY)
    html = client.get("/llm").text
    assert "из окружения" in html
    assert_no_key(html)
    # a key in the database
    new_provider(db, name="Own")
    assert "задан" in client.get("/llm").text
    # an unreadable ciphertext
    by_name(db, "Own").api_key_enc = "not-a-fernet-token"
    db.flush()
    html = client.get("/llm").text
    assert "не читается" in html
    assert "not-a-fernet-token" not in html


def test_last_check_is_shown(client, db):
    provider = new_provider(db, name="Checked")
    reg.set_provider_check(
        db, provider.id, "ок: m1, $0.0001", datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
    )

    html = client.get("/llm").text

    assert "ок: m1, $0.0001" in html
    assert "05.01.2026" in html or "2026-01-05" in html


def test_only_delete_button_asks_for_confirmation(client, db):
    new_provider(db, name="A")
    new_provider(db, name="B")
    html = client.get("/llm").text

    providers = 3  # seed + A + B
    models = 1  # the seed model
    checks = 1  # the paid "Проверить" button of the seed model
    assert html.count("hx-confirm=") == providers + models + checks
    tags = re.findall(r"<form[^>]*hx-confirm=[^>]*>", html)
    assert all("/delete" in tag or "/check" in tag for tag in tags)
    assert sum("/check" in tag for tag in tags) == checks


# --- add -----------------------------------------------------------------------------------------


def test_add_provider_encrypts_key(client, db):
    response = add(client)

    assert response.status_code == 303
    assert response.headers["location"] == "/llm"
    provider = by_name(db, "OpenRouter")
    assert provider.kind == "openai_compat"
    assert provider.api_key_enc and provider.api_key_enc != KEY
    assert decrypt(provider.api_key_enc) == KEY
    assert provider.is_enabled
    page = client.get("/llm")
    assert "OpenRouter" in page.text
    assert_no_key(page.text)


def test_add_provider_htmx_returns_part_with_message(client, db):
    response = client.post(
        "/llm/providers",
        data={
            "name": "Part",
            "kind": "openai_compat",
            "base_url": "https://p.example/v1",
            "api_key": KEY,
        },
        headers=HTMX,
    )

    assert response.status_code == 200
    assert "<html" not in response.text
    assert "Провайдер добавлен." in response.text
    assert "Part" in response.text
    assert_no_key(response.text)
    assert by_name(db, "Part").api_key_enc


def test_validation_error_returns_input_but_not_the_key(client, db):
    for headers in ({}, HTMX):
        response = client.post(
            "/llm/providers",
            data={
                "name": "Evil",
                "kind": "openai_compat",
                "base_url": "http://evil.example",
                "api_key": KEY,
            },
            headers=headers,
        )

        assert response.status_code == 400
        assert "https://" in response.text
        assert 'class="status fail"' in response.text
        assert "http://evil.example" in response.text  # the typed input comes back
        assert 'value="Evil"' in response.text
        assert_no_key(response.text)
    assert db.scalars(select(LlmProvider).where(LlmProvider.name == "Evil")).first() is None


def test_http_is_allowed_for_localhost_only(client, db):
    ok = add(client, name="Ollama", base_url="http://localhost:11434/v1", api_key="ollama")
    bad = add(client, name="Bad", base_url="http://example.com/v1")

    assert ok.status_code == 303
    assert bad.status_code == 400


def test_duplicate_name_is_400(client, db):
    assert add(client).status_code == 303

    response = add(client)

    assert response.status_code == 400
    assert "уже есть" in response.text
    assert_no_key(response.text)
    assert len(db.scalars(select(LlmProvider).where(LlmProvider.name == "OpenRouter")).all()) == 1


def test_openai_compat_needs_a_key_deepseek_does_not(client, db):
    assert add(client, api_key="").status_code == 400
    assert by_name(db, "DeepSeek")  # seed untouched

    ok = add(
        client, name="DeepSeek 2", kind="deepseek", base_url="https://api.deepseek.com", api_key=""
    )

    assert ok.status_code == 303
    assert by_name(db, "DeepSeek 2").api_key_enc is None


def test_unknown_kind_is_400(client):
    assert add(client, kind="anthropic").status_code == 400


# --- edit ----------------------------------------------------------------------------------------


def test_rename_keeps_the_key(client, db):
    provider = new_provider(db, name="Old")
    enc = provider.api_key_enc

    response = client.post(
        f"/llm/providers/{provider.id}",
        data={"name": "New", "base_url": provider.base_url},
    )

    assert response.status_code == 303
    db.refresh(provider)
    assert provider.name == "New"
    assert provider.api_key_enc == enc


def test_changing_base_url_erases_the_key(client, db):
    provider = new_provider(db, name="Moving")

    response = client.post(
        f"/llm/providers/{provider.id}",
        data={"name": "Moving", "base_url": "https://other.example/v1"},
        headers=HTMX,
    )

    assert response.status_code == 200
    assert "ключ стёрт" in response.text
    db.refresh(provider)
    assert provider.base_url == "https://other.example/v1"
    assert provider.api_key_enc is None
    assert "нет</span>" in response.text


def test_edit_form_has_the_hint_about_the_key(client, db):
    new_provider(db)

    assert "Смена адреса сотрёт ключ" in client.get("/llm").text


def test_edit_with_evil_url_is_400_and_changes_nothing(client, db):
    provider = new_provider(db, name="Stay")
    enc = provider.api_key_enc
    db.commit()  # the route rolls back on 400: keep the setup

    response = client.post(
        f"/llm/providers/{provider.id}",
        data={"name": "Renamed", "base_url": "http://evil.example"},
        headers=HTMX,
    )

    assert response.status_code == 400
    db.refresh(provider)
    assert provider.name == "Stay"
    assert provider.base_url == "https://api.example.com/v1"
    assert provider.api_key_enc == enc
    assert_no_key(response.text)


def test_edit_to_taken_name_is_400(client, db):
    new_provider(db, name="One")
    two = new_provider(db, name="Two")

    response = client.post(
        f"/llm/providers/{two.id}", data={"name": "One", "base_url": two.base_url}
    )

    assert response.status_code == 400
    assert "уже есть" in response.text


def test_edit_missing_provider_is_400(client):
    response = client.post(
        "/llm/providers/999999", data={"name": "X", "base_url": "https://x.example"}
    )

    assert response.status_code == 400
    assert "не найден" in response.text


# --- key -----------------------------------------------------------------------------------------


def test_replace_key(client, db):
    provider = new_provider(db, name="Rekey")
    old = provider.api_key_enc

    response = client.post(
        f"/llm/providers/{provider.id}/key", data={"api_key": NEW_KEY}, headers=HTMX
    )

    assert response.status_code == 200
    assert "Ключ заменён." in response.text
    assert_no_key(response.text)
    db.refresh(provider)
    assert provider.api_key_enc != old
    assert decrypt(provider.api_key_enc) == NEW_KEY
    assert_no_key(client.get("/llm").text)


def test_blank_key_is_400_and_keeps_the_old_one(client, db):
    provider = new_provider(db, name="Keep")
    old = provider.api_key_enc
    db.commit()  # the route rolls back on 400: keep the setup

    response = client.post(f"/llm/providers/{provider.id}/key", data={"api_key": "   "})

    assert response.status_code == 400
    assert "Укажите ключ" in response.text
    db.refresh(provider)
    assert provider.api_key_enc == old


# --- enable / disable / delete -------------------------------------------------------------------


def test_disable_and_enable(client, db):
    provider = new_provider(db, name="Toggle")

    off = client.post(f"/llm/providers/{provider.id}/disable", headers=HTMX)
    assert off.status_code == 200
    assert "Провайдер выключен." in off.text
    db.refresh(provider)
    assert provider.is_enabled is False

    on = client.post(f"/llm/providers/{provider.id}/enable")
    assert on.status_code == 303
    db.refresh(provider)
    assert provider.is_enabled is True


def test_disable_provider_of_assigned_model_is_400(client, db):
    provider = new_provider(db, name="Busy")
    model = new_model(db, provider)
    set_setting(db, "llm_routes", route(db, digest=model.id))
    db.commit()  # the route rolls back on 400: keep the setup

    response = client.post(f"/llm/providers/{provider.id}/disable", headers=HTMX)

    assert response.status_code == 400
    assert "Сначала назначьте другую модель" in response.text
    db.refresh(provider)
    assert provider.is_enabled is True


def test_disable_seed_provider_with_default_model_is_400(client, db):
    seed = by_name(db, "DeepSeek")

    response = client.post(f"/llm/providers/{seed.id}/disable")

    assert response.status_code == 400
    assert "Сначала назначьте другую модель" in response.text


def test_delete_provider(client, db):
    provider = new_provider(db, name="Gone")

    response = client.post(f"/llm/providers/{provider.id}/delete")

    assert response.status_code == 303
    assert db.scalars(select(LlmProvider).where(LlmProvider.name == "Gone")).first() is None


def test_delete_provider_with_model_is_400(client, db):
    provider = new_provider(db, name="HasModel")
    new_model(db, provider)
    db.commit()  # the route rolls back on 400: keep the setup

    response = client.post(f"/llm/providers/{provider.id}/delete", headers=HTMX)

    assert response.status_code == 400
    assert 'class="status fail"' in response.text
    assert by_name(db, "HasModel")


def test_routes_are_untouched_by_provider_actions(client, db):
    before = get_setting(db, "llm_routes")
    add(client)

    assert get_setting(db, "llm_routes") == before


# --- models --------------------------------------------------------------------------------------


def model_form(provider_id: int, **over) -> dict:
    data = {
        "provider_id": str(provider_id),
        "model_name": "gpt-x",
        "label": "GPT X",
        "price_input": "1,5",
        "price_input_cached": "0.1",
        "price_output": "6",
        "price_peak_multiplier": "2",
        "peak_hours": "1-4, 6-10",
        "json_mode": "on",
        "max_output_tokens": "4000",
        "note": "тест",
    }
    data.update(over)
    return data


def model_by_name(db: Session, name: str) -> LlmModel | None:
    return db.scalars(select(LlmModel).where(LlmModel.model_name == name)).first()


def test_models_table_shows_seed_model(client, db):
    html = client.get("/llm").text

    assert "deepseek-flash" in html
    assert "DeepSeek Flash" in html
    assert "1-4, 6-10" in html  # peak hours of the seed
    assert "0.003" in html  # cached input price via fmt_num
    assert "По умолчанию" in html  # where it is used
    assert "Моделей нет." not in html


def test_models_table_without_peaks_says_none(client, db):
    provider = new_provider(db, name="NoPeaks")
    new_model(db, provider, name="calm", label="Calm", peak_hours=[])

    html = client.get("/llm").text

    assert "<td>нет</td>" in html
    assert "calm" in html


def test_used_for_lists_route_labels(client, db):
    provider = new_provider(db, name="Router")
    model = new_model(db, provider, name="routed", label="Routed")
    set_setting(db, "llm_routes", route(db, digest=model.id, profile=model.id))

    html = client.get("/llm").text

    assert "Сводка, Профиль канала" in html


def test_add_model(client, db):
    provider = new_provider(db, name="Prov")

    response = client.post("/llm/models", data=model_form(provider.id))

    assert response.status_code == 303
    assert response.headers["location"] == "/llm"
    model = model_by_name(db, "gpt-x")
    assert model.provider_id == provider.id
    assert model.label == "GPT X"
    assert model.prices == {
        "input": 1.5,
        "input_cached": 0.1,
        "output": 6.0,
        "peak_multiplier": 2.0,
    }
    assert model.peak_hours_utc == [[1, 4], [6, 10]]
    assert model.json_mode is True
    assert model.max_output_tokens == 4000
    assert model.note == "тест"
    assert model.is_enabled


def test_add_model_htmx_returns_part_and_unchecked_json_is_false(client, db):
    provider = new_provider(db, name="Prov")
    data = model_form(provider.id, peak_hours="", max_output_tokens="")
    del data["json_mode"]

    response = client.post("/llm/models", data=data, headers=HTMX)

    assert response.status_code == 200
    assert "<html" not in response.text
    assert "Модель добавлена." in response.text
    assert "gpt-x" in response.text
    model = model_by_name(db, "gpt-x")
    assert model.json_mode is False
    assert model.max_output_tokens is None
    assert model.peak_hours_utc == []


def test_add_model_zero_output_price_is_400_with_parse_prices_text(client, db):
    provider = new_provider(db, name="Prov")
    db.commit()

    for headers in ({}, HTMX):
        response = client.post(
            "/llm/models", data=model_form(provider.id, price_output="0"), headers=headers
        )

        assert response.status_code == 400
        assert "«Выход»: цена должна быть больше нуля." in response.text
        assert 'class="status fail"' in response.text
        assert 'value="gpt-x"' in response.text  # the input comes back
    assert model_by_name(db, "gpt-x") is None


def test_add_model_bad_peak_hours_is_400(client, db):
    provider = new_provider(db, name="Prov")
    db.commit()

    response = client.post("/llm/models", data=model_form(provider.id, peak_hours="4-1"))

    assert response.status_code == 400
    assert "час начала должен быть меньше часа конца" in response.text
    assert model_by_name(db, "gpt-x") is None


@pytest.mark.parametrize("value", ["0", "1000001", "abc", "1.5", "-3"])
def test_add_model_bad_max_output_tokens_is_400(client, db, value):
    provider = new_provider(db, name="Prov")
    db.commit()

    response = client.post("/llm/models", data=model_form(provider.id, max_output_tokens=value))

    assert response.status_code == 400
    assert "Лимит ответа" in response.text
    assert model_by_name(db, "gpt-x") is None


def test_add_model_price_is_not_a_number_is_400(client, db):
    provider = new_provider(db, name="Prov")
    db.commit()

    response = client.post("/llm/models", data=model_form(provider.id, price_input="дёшево"))

    assert response.status_code == 400
    assert "«Вход»: ожидается число." in response.text


def test_add_duplicate_model_and_unknown_provider_are_400(client, db):
    provider = new_provider(db, name="Prov")
    db.commit()
    assert client.post("/llm/models", data=model_form(provider.id)).status_code == 303
    db.commit()

    dup = client.post("/llm/models", data=model_form(provider.id))
    missing = client.post("/llm/models", data=model_form(999999, model_name="other"))

    assert dup.status_code == 400
    assert "уже есть" in dup.text
    assert missing.status_code == 400
    assert "не найден" in missing.text


def test_model_error_is_shown_in_the_models_part_only(client, db):
    provider = new_provider(db, name="Prov")
    db.commit()

    html = client.post("/llm/models", data=model_form(provider.id, price_output="0")).text

    assert html.count('class="status fail"') == 1
    assert html.index("цена должна быть больше нуля") > html.index('id="llm-models"')


def test_edit_model(client, db):
    provider = new_provider(db, name="Prov")
    model = new_model(db, provider, name="m-edit", label="Old")

    response = client.post(
        f"/llm/models/{model.id}",
        data=model_form(
            provider.id,
            label="New label",
            price_output="9",
            peak_hours="",
            max_output_tokens="",
            note="",
        )
        | {"model_name": "ignored"},
        headers=HTMX,
    )

    assert response.status_code == 200
    assert "Модель сохранена." in response.text
    db.refresh(model)
    assert model.label == "New label"
    assert model.prices["output"] == 9.0
    assert model.peak_hours_utc == []
    assert model.max_output_tokens is None
    assert model.note is None
    assert model.model_name == "m-edit"  # name and provider do not change
    assert model.provider_id == provider.id


def test_edit_model_bad_input_is_400_and_changes_nothing(client, db):
    provider = new_provider(db, name="Prov")
    model = new_model(db, provider, name="m-keep", label="Keep")
    db.commit()

    response = client.post(
        f"/llm/models/{model.id}",
        data=model_form(provider.id, label="Changed", price_input="0"),
        headers=HTMX,
    )

    assert response.status_code == 400
    assert "«Вход»: цена должна быть больше нуля." in response.text
    assert 'value="Changed"' in response.text
    db.refresh(model)
    assert model.label == "Keep"


def test_edit_missing_model_is_400(client):
    response = client.post("/llm/models/999999", data=model_form(1))

    assert response.status_code == 400
    assert "не найдена" in response.text


def test_disable_and_enable_model(client, db):
    provider = new_provider(db, name="Prov")
    model = new_model(db, provider)

    off = client.post(f"/llm/models/{model.id}/disable", headers=HTMX)
    assert off.status_code == 200
    assert "Модель выключена." in off.text
    db.refresh(model)
    assert model.is_enabled is False

    on = client.post(f"/llm/models/{model.id}/enable")
    assert on.status_code == 303
    db.refresh(model)
    assert model.is_enabled is True


def test_disable_assigned_model_is_400(client, db):
    provider = new_provider(db, name="Prov")
    model = new_model(db, provider)
    set_setting(db, "llm_routes", route(db, digest=model.id))
    db.commit()

    response = client.post(f"/llm/models/{model.id}/disable", headers=HTMX)

    assert response.status_code == 400
    assert "Сначала назначьте другую модель" in response.text
    db.refresh(model)
    assert model.is_enabled is True


def test_delete_model_without_history(client, db):
    provider = new_provider(db, name="Prov")
    model = new_model(db, provider, name="gone")

    response = client.post(f"/llm/models/{model.id}/delete")

    assert response.status_code == 303
    assert model_by_name(db, "gone") is None


def test_delete_model_with_history_is_400_only_disable(client, db):
    provider = new_provider(db, name="Prov")
    model = new_model(db, provider, name="used")
    db.add(LlmUsage(purpose="extraction", priority="daily", model="used", model_id=model.id))
    db.commit()

    response = client.post(f"/llm/models/{model.id}/delete", headers=HTMX)

    assert response.status_code == 400
    assert "выключите её" in response.text
    assert model_by_name(db, "used") is not None


def test_delete_assigned_model_is_400(client, db):
    provider = new_provider(db, name="Prov")
    model = new_model(db, provider, name="assigned")
    set_setting(db, "llm_routes", route(db, draft=model.id))
    db.commit()

    response = client.post(f"/llm/models/{model.id}/delete")

    assert response.status_code == 400
    assert "Сначала назначьте другую модель" in response.text
    assert model_by_name(db, "assigned") is not None


def test_statistics_on_the_page(client, db):
    provider = new_provider(db, name="Prov")
    model = new_model(db, provider, name="busy", label="Busy model")
    for ok, cost in ((True, 0.02), (True, 0.04), (False, 0.01), (True, 0.04)):
        db.add(
            LlmUsage(
                purpose="extraction",
                priority="daily",
                model="busy",
                model_id=model.id,
                input_tokens=1000,
                cached_tokens=500,
                output_tokens=200,
                cost_usd=cost,
                ok=ok,
                items=10,
            )
        )
    db.flush()

    html = client.get("/llm").text

    assert "Статистика за 30 дней" in html
    row = html[html.index("<td>Busy model</td>") :]
    row = row[: row.index("</tr>")]
    cells = re.findall(r"<td class=\"num\">(.*?)</td>", row)
    # calls, ok share, cost, avg cost of a post, avg input, avg output
    assert cells == ["4", "75%", "$0.1100", "$0.0033", "1 500", "200"]


def test_model_without_calls_has_empty_statistics(client, db):
    provider = new_provider(db, name="Prov")
    new_model(db, provider, name="idle", label="Idle model")

    html = client.get("/llm").text

    row = html[html.index("<td>Idle model</td>") :]
    row = row[: row.index("</tr>")]
    assert re.findall(r"<td class=\"num\">(.*?)</td>", row) == ["0", "—", "—", "—", "—", "—"]


def test_models_do_not_touch_routes(client, db):
    provider = new_provider(db, name="Prov")
    before = get_setting(db, "llm_routes")

    client.post("/llm/models", data=model_form(provider.id))

    assert get_setting(db, "llm_routes") == before


# --- routes --------------------------------------------------------------------------------------


def routes_form(db: Session, **over) -> dict:
    """Form data of the routes: `default` is the current one, the rest are "as default"."""
    data = {f"route_{key}": "" for key in reg.ROUTE_KEYS}
    data["route_default"] = str(seed_model_id(db))
    data.update(over)
    return data


def select_html(html: str, key: str) -> str:
    part = html[html.index(f'name="route_{key}"') :]
    return part[: part.index("</select>")]


def test_routes_form_lists_enabled_models_only(client, db):
    provider = new_provider(db, name="Prov")
    on = new_model(db, provider, name="on", label="Enabled one")
    off = new_model(db, provider, name="off", label="Disabled one")
    reg.set_model_enabled(db, off.id, False)
    db.commit()

    html = client.get("/llm").text

    part = html[html.index('id="llm-routes"') :]
    assert "Enabled one" in part
    assert "Disabled one" not in part
    for key in reg.ROUTE_KEYS:
        assert f'name="route_{key}"' in part
    assert "как по умолчанию" not in select_html(part, "default")
    digest = select_html(part, "digest")
    assert "как по умолчанию" in digest
    assert f'value="{on.id}"' in digest


def test_routes_form_shows_current_choice(client, db):
    model = new_model(db, new_provider(db, name="Prov"))
    set_setting(db, "llm_routes", route(db, profile=model.id))
    db.commit()

    html = client.get("/llm").text

    assert f'<option value="{model.id}" selected>' in select_html(html, "profile")
    assert '<option value="" selected>' in select_html(html, "digest")


def test_save_routes(client, db):
    model = new_model(db, new_provider(db, name="Prov"))
    data = routes_form(db, route_digest=str(model.id), route_profile=str(model.id))

    response = client.post("/llm/routes", data=data)

    assert response.status_code == 303
    saved = get_setting(db, "llm_routes")
    assert saved["digest"] == model.id
    assert saved["profile"] == model.id
    assert saved["default"] == seed_model_id(db)
    assert saved["extraction"] is None
    assert set(saved) == set(reg.ROUTE_KEYS)


def test_save_routes_htmx_returns_part_with_message(client, db):
    model = new_model(db, new_provider(db, name="Prov"))

    response = client.post(
        "/llm/routes", data=routes_form(db, route_draft=str(model.id)), headers=HTMX
    )

    assert response.status_code == 200
    assert "Назначения сохранены." in response.text
    assert "<html" not in response.text
    assert get_setting(db, "llm_routes")["draft"] == model.id


def test_back_to_default_saves_null(client, db):
    model = new_model(db, new_provider(db, name="Prov"))
    set_setting(db, "llm_routes", route(db, digest=model.id))
    db.commit()

    response = client.post("/llm/routes", data=routes_form(db))

    assert response.status_code == 303
    assert get_setting(db, "llm_routes")["digest"] is None


def test_disabled_model_in_routes_is_400_and_changes_nothing(client, db):
    model = new_model(db, new_provider(db, name="Prov"), label="Off model")
    reg.set_model_enabled(db, model.id, False)
    db.commit()
    before = get_setting(db, "llm_routes")

    response = client.post(
        "/llm/routes", data=routes_form(db, route_extraction=str(model.id)), headers=HTMX
    )

    assert response.status_code == 400
    assert 'class="status fail"' in response.text
    assert "выключена" in response.text
    assert get_setting(db, "llm_routes") == before


def test_routes_error_is_shown_in_the_routes_part_only(client, db):
    response = client.post("/llm/routes", data=routes_form(db, route_digest="abc"))

    assert response.status_code == 400
    html = response.text
    assert "Неверная модель" in html
    assert (
        "Неверная модель" not in html[html.index('id="llm-models"') : html.index('id="llm-routes"')]
    )


def test_routes_without_default_is_400(client, db):
    before = get_setting(db, "llm_routes")

    response = client.post("/llm/routes", data=routes_form(db, route_default=""))

    assert response.status_code == 400
    assert "по умолчанию" in response.text
    assert get_setting(db, "llm_routes") == before


def test_routes_with_missing_model_is_400(client, db):
    before = get_setting(db, "llm_routes")

    response = client.post("/llm/routes", data=routes_form(db, route_draft="999999"))

    assert response.status_code == 400
    assert get_setting(db, "llm_routes") == before


def test_invalid_routes_form_keeps_typed_choice(client, db):
    off = new_model(db, new_provider(db, name="Prov"))
    reg.set_model_enabled(db, off.id, False)
    other = new_model(db, new_provider(db, name="Prov2"), name="m2", label="Second")
    db.commit()

    response = client.post(
        "/llm/routes",
        data=routes_form(db, route_digest=str(other.id), route_draft=str(off.id)),
    )

    assert response.status_code == 400
    assert f'<option value="{other.id}" selected>' in select_html(response.text, "digest")


# --- check ---------------------------------------------------------------------------------------


class FakeLLM:
    def __init__(self, *, error: Exception | None = None):
        self.result = SimpleNamespace(cost_usd=0.000123, model="m1", text="{}")
        self.error = error
        self.calls: list[dict] = []

    def __call__(self, session, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return self.result


@pytest.fixture
def fake_llm(client):
    llm = FakeLLM()
    app.dependency_overrides[get_llm] = lambda: llm
    return llm


def test_check_calls_ping_with_the_model(client, db, fake_llm):
    provider = new_provider(db, name="Prov")
    model = new_model(db, provider, name="m1")
    db.commit()

    response = client.post(f"/llm/models/{model.id}/check", headers=HTMX)

    assert response.status_code == 200
    assert len(fake_llm.calls) == 1
    call = fake_llm.calls[0]
    assert call["model_id"] == model.id
    assert call["max_tokens"] == 50
    assert call["purpose"] == "ping"
    assert call["priority"] == "daily"
    assert call["json_mode"] is True
    assert "JSON" in call["user"]
    assert "ок: m1, $0.000123" in response.text
    assert "<html" not in response.text
    db.refresh(provider)
    assert provider.last_check_result == "ок: m1, $0.000123"
    assert provider.last_check_at is not None


def test_check_plain_form_redirects(client, db, fake_llm):
    model = new_model(db, new_provider(db, name="Prov"))
    db.commit()

    response = client.post(f"/llm/models/{model.id}/check")

    assert response.status_code == 303
    assert response.headers["location"] == "/llm"


def test_check_result_is_shown_on_the_page(client, db, fake_llm):
    model = new_model(db, new_provider(db, name="Prov"))
    db.commit()
    client.post(f"/llm/models/{model.id}/check")

    assert "ок: m1, $0.000123" in client.get("/llm").text


def test_check_auth_error_is_saved_without_the_key(client, db):
    provider = new_provider(db, name="Prov")
    model = new_model(db, provider)
    db.commit()
    error = LLMAuthError(f"Ключ провайдера «Prov» не принят (HTTP 401), {KEY}")
    app.dependency_overrides[get_llm] = lambda: FakeLLM(error=error)

    response = client.post(f"/llm/models/{model.id}/check", headers=HTMX)

    assert response.status_code == 400
    assert "Ошибка обращения к LLM" in response.text
    assert "не принят" in response.text
    assert_no_key(response.text, KEY)
    db.refresh(provider)
    assert "не принят" in provider.last_check_result
    assert KEY not in provider.last_check_result
    assert provider.last_check_at is not None
    assert_no_key(client.get("/llm").text, KEY)


def test_check_llm_error_is_saved(client, db):
    provider = new_provider(db, name="Prov")
    model = new_model(db, provider)
    db.commit()
    app.dependency_overrides[get_llm] = lambda: FakeLLM(error=LLMError("сеть недоступна"))

    response = client.post(f"/llm/models/{model.id}/check")

    assert response.status_code == 400
    assert "сеть недоступна" in response.text
    db.refresh(provider)
    assert provider.last_check_result == "сеть недоступна"


def test_check_over_budget_is_400_and_saves_nothing(client, db):
    provider = new_provider(db, name="Prov")
    model = new_model(db, provider)
    db.commit()
    app.dependency_overrides[get_llm] = lambda: FakeLLM(error=BudgetExceeded("limit"))

    response = client.post(f"/llm/models/{model.id}/check", headers=HTMX)

    assert response.status_code == 400
    assert "Месячный лимит расходов на LLM исчерпан." in response.text
    db.refresh(provider)
    assert provider.last_check_at is None
    assert provider.last_check_result is None


def test_check_in_peak_hours_is_400(client, db):
    provider = new_provider(db, name="Prov")
    model = new_model(db, provider)
    db.commit()
    app.dependency_overrides[get_llm] = lambda: FakeLLM(error=PeakHoursDeferred("peak"))

    response = client.post(f"/llm/models/{model.id}/check", headers=HTMX)

    assert response.status_code == 400
    assert "часы пик" in response.text
    db.refresh(provider)
    assert provider.last_check_at is None


def test_check_missing_model_is_400(client, db, fake_llm):
    response = client.post("/llm/models/999999/check", headers=HTMX)

    assert response.status_code == 400
    assert fake_llm.calls == []


# --- security ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/llm/providers",
        "/llm/providers/1",
        "/llm/providers/1/key",
        "/llm/providers/1/enable",
        "/llm/providers/1/disable",
        "/llm/providers/1/delete",
        "/llm/models",
        "/llm/models/1",
        "/llm/models/1/enable",
        "/llm/models/1/disable",
        "/llm/models/1/delete",
        "/llm/models/1/check",
        "/llm/routes",
    ],
)
def test_foreign_origin_is_403(client, db, path):
    response = client.post(
        path, data={"name": "X", "api_key": KEY}, headers={"Origin": "http://evil.example"}
    )

    assert response.status_code == 403
    assert db.scalars(select(LlmProvider).where(LlmProvider.name == "X")).first() is None
