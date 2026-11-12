from fastapi.testclient import TestClient

from web.app import app

client = TestClient(app)


def test_health_with_real_db():
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "db": True}


def test_index_is_the_digest_page_with_menu():
    response = client.get("/")

    assert response.status_code == 200
    assert "Построить сейчас" in response.text
    for title in (
        "Сводка",
        "Каналы",
        "Метрики",
        "Промпты",
        "Прогнозы",
        "Расходы и настройки",
        "Разработчик",
    ):
        assert title in response.text


def test_htmx_is_served_locally():
    index = client.get("/")
    assert "unpkg.com" not in index.text
    assert "/static/htmx.min.js" in index.text

    script = client.get("/static/htmx.min.js")
    assert script.status_code == 200
    assert "htmx" in script.text


def test_db_down_is_reported(monkeypatch):
    monkeypatch.setattr("web.routes.pages.db_is_up", lambda: False)

    assert client.get("/health").json() == {"status": "ok", "db": False}


def test_stub_pages_open():
    for path in ("/forecasts",):
        assert client.get(path).status_code == 200
