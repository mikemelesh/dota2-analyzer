from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app.core.config import settings
from app.db.session import Base, engine, ensure_snapshot_columns
from app.api.routes import router
# Ensure all models register before create_all
from app.models import (  # noqa: F401
    HeroStat,
    Team,
    ItemTimingScenario,
    MatchPredictionSnapshot,
    TelegramSubscriber,
    TelegramNotification,
)
from app.services.telegram_bot import bot_runner

Base.metadata.create_all(bind=engine)
ensure_snapshot_columns()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if settings.TELEGRAM_BOT_ENABLED and settings.TELEGRAM_BOT_TOKEN:
        await bot_runner.start()
    try:
        yield
    finally:
        await bot_runner.stop()


app = FastAPI(
    title="Dota 2 Win Rate Analyzer",
    description="Pre-match, draft, and live win probability analysis using OpenDota API",
    version="1.0.0",
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(router)


@app.exception_handler(httpx.HTTPStatusError)
async def opendota_http_error_handler(_request: Request, exc: httpx.HTTPStatusError):
    status = exc.response.status_code
    if status == 429:
        return JSONResponse(
            status_code=429,
            content={"detail": "OpenDota API rate limit reached (429). Please retry shortly."},
        )
    if status == 404:
        return JSONResponse(status_code=404, content={"detail": "Resource not found on OpenDota."})
    return JSONResponse(
        status_code=502,
        content={"detail": f"Upstream OpenDota error (HTTP {status})."},
    )


@app.exception_handler(httpx.RequestError)
async def opendota_network_error_handler(_request: Request, _exc: httpx.RequestError):
    return JSONResponse(
        status_code=503,
        content={"detail": "OpenDota API temporarily unreachable."},
    )


@app.get("/health")
def health_check():
    return {"status": "online"}


# Serve frontend static files (registered AFTER API & health routes)
frontend_dist = Path(__file__).parent.parent / "frontend" / "dist"
if frontend_dist.exists():
    app.mount("/", StaticFiles(directory=str(frontend_dist), html=True), name="frontend")