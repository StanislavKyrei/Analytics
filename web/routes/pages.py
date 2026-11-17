from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from core.db.session import db_is_up
from web.templating import MENU, templates

# Sections served by their own routers; the rest are stubs.
IMPLEMENTED = {
    "/",
    "/stories",
    "/channels",
    "/questions",
    "/metrics",
    "/prompts",
    "/gold",
    "/forecasts",
    "/drafts",
    "/settings",
    "/llm",
    "/dev",
}

router = APIRouter()


@router.get("/health")
def health() -> dict:
    return {"status": "ok", "db": db_is_up()}


def _make_stub(title: str):
    def stub(request: Request):
        return templates.TemplateResponse(request, "stub.html", {"title": title})

    return stub


for _path, _title in MENU:
    if _path in IMPLEMENTED:
        continue
    router.add_api_route(_path, _make_stub(_title), methods=["GET"], response_class=HTMLResponse)
