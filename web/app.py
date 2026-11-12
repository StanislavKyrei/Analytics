from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from core.db.session import SessionLocal
from core.prompts import sync_prompts_at_startup
from web.routes import (
    channels,
    dev,
    digests,
    drafts,
    forecasts,
    metrics,
    pages,
    posts,
    prompts,
    settings,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Load starting prompt texts (idempotent; an error is logged and does not stop the app).
    sync_prompts_at_startup(SessionLocal)
    yield


app = FastAPI(title="geo-analytics", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
app.include_router(pages.router)
app.include_router(digests.router)
app.include_router(drafts.router)
app.include_router(channels.router)
app.include_router(forecasts.router)
app.include_router(metrics.router)
app.include_router(posts.router)
app.include_router(prompts.router)
app.include_router(settings.router)
app.include_router(dev.router)
