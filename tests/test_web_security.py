from collections.abc import Iterator
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from starlette.middleware.trustedhost import TrustedHostMiddleware

from core.db.settings import get_setting
from web.app import app
from web.deps import get_session
from web.security import OriginCheckMiddleware, allowed_hosts, allowed_origins

OWN = "http://127.0.0.1:8000"
FORM = {"limit": "33", "reserve": "4"}


@pytest.fixture
def client(db: Session, monkeypatch) -> Iterator[TestClient]:
    monkeypatch.setattr("web.templating.session_factory", lambda: nullcontext(db))
    app.dependency_overrides[get_session] = lambda: db
    yield TestClient(app, follow_redirects=False)
    app.dependency_overrides.clear()


def test_allowed_origins_default_and_admin_url():
    assert allowed_origins(SimpleNamespace(admin_url="http://127.0.0.1:8000")) == {
        OWN,
        "http://localhost:8000",
    }
    got = allowed_origins(SimpleNamespace(admin_url="https://admin.example.com:8443/some/path/"))
    assert got == {OWN, "http://localhost:8000", "https://admin.example.com:8443"}


def test_allowed_hosts():
    got = allowed_hosts(SimpleNamespace(admin_url="https://admin.example.com:8443/x"))
    assert set(got) == {"admin.example.com", "127.0.0.1", "localhost", "testserver"}


def test_foreign_origin_is_rejected_and_setting_unchanged(client: TestClient, db: Session):
    before = get_setting(db, "monthly_limit_usd")
    response = client.post("/settings/limits", data=FORM, headers={"Origin": "http://evil.example"})
    assert response.status_code == 403
    assert "Origin" in response.text or "запрос" in response.text.lower()
    assert "<html" not in response.text.lower()
    assert get_setting(db, "monthly_limit_usd") == before


def test_own_origin_passes(client: TestClient, db: Session):
    response = client.post("/settings/limits", data=FORM, headers={"Origin": OWN})
    assert response.status_code == 200
    assert get_setting(db, "monthly_limit_usd") == 33


def test_origin_null_is_rejected(client: TestClient):
    assert client.post("/settings/limits", data=FORM, headers={"Origin": "null"}).status_code == 403


def test_cross_site_without_origin_is_rejected(client: TestClient, db: Session):
    before = get_setting(db, "monthly_limit_usd")
    response = client.post("/settings/limits", data=FORM, headers={"Sec-Fetch-Site": "cross-site"})
    assert response.status_code == 403
    assert get_setting(db, "monthly_limit_usd") == before


@pytest.mark.parametrize("site", ["same-origin", "none"])
def test_same_origin_fetch_site_passes(client: TestClient, site):
    response = client.post("/settings/limits", data=FORM, headers={"Sec-Fetch-Site": site})
    assert response.status_code == 200


def test_foreign_get_is_not_blocked(client: TestClient):
    response = client.get("/health", headers={"Origin": "http://evil.example"})
    assert response.status_code == 200


def test_foreign_host_is_rejected(client: TestClient):
    assert client.get("/health", headers={"Host": "evil.example"}).status_code == 400


def test_healthcheck_host_passes(client: TestClient):
    assert client.get("/health", headers={"Host": "127.0.0.1:8000"}).status_code == 200


def test_security_headers_on_health_and_on_rejection(client: TestClient):
    for response in (
        client.get("/health"),
        client.post("/settings/limits", data=FORM, headers={"Origin": "http://evil.example"}),
    ):
        assert response.headers["X-Frame-Options"] == "DENY"
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.headers["Referrer-Policy"] == "same-origin"


def test_admin_url_origin_and_host_from_settings():
    values = SimpleNamespace(admin_url="https://admin.example.com:8443")
    mini = FastAPI()
    mini.add_middleware(OriginCheckMiddleware, settings=values)
    mini.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts(values))

    @mini.post("/x")
    def post_x():
        return {"ok": True}

    c = TestClient(mini)
    ok = c.post("/x", headers={"Origin": "https://admin.example.com:8443"})
    assert ok.status_code == 200
    assert c.post("/x", headers={"Origin": OWN}).status_code == 200
    assert c.post("/x", headers={"Origin": "https://admin.example.com"}).status_code == 403
    assert c.post("/x", headers={"Host": "admin.example.com:8443"}).status_code == 200
