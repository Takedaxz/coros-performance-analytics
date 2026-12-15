"""FastAPI application entry point."""

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from uuid import UUID

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from pydantic import ValidationError

from src.api.routes import (
    activity_router,
    ai_router,
    auth_router,
    dashboard_router,
    feeling_router,
    settings_router,
    sync_router,
    training_plan_router,
)
from src.api.routes.zepp_routes import router as zepp_router
from src.config import get_settings
from src.db.engine import async_session_factory
from src.sync.zepp import ZeppSyncError, sync_zepp, zepp_provider

settings = get_settings()
logger = logging.getLogger(__name__)


async def _scheduled_sync_loop() -> None:
    from src.api.routes.sync_routes import run_scheduled_sync

    interval_seconds = settings.sync_interval_minutes * 60
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            await run_scheduled_sync()
        except Exception:
            logger.exception("scheduled_sync_failed")
        if zepp_provider():
            try:
                async with async_session_factory.begin() as db:
                    await sync_zepp(db)
            except ZeppSyncError as exc:
                logger.warning("scheduled_zepp_sync_failed: %s", exc)
            except ValidationError:
                logger.warning("scheduled_zepp_sync_invalid_response")
            except Exception:
                logger.exception("scheduled_zepp_sync_failed")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Application startup and shutdown lifecycle."""
    import os

    from sqlalchemy import text

    from src.db.engine import engine
    from src.db.models import Base

    os.makedirs(settings.raw_file_store_path, exist_ok=True)
    # Create any tables that don't exist yet (idempotent — safe to run every boot)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        owner_id = (
            await conn.execute(
                text("SELECT id FROM users WHERE email = :email LIMIT 1"),
                {"email": settings.owner_email},
            )
        ).scalar_one_or_none()
        if owner_id is None:
            await conn.execute(
                text(
                    "INSERT INTO users (id, email, timezone, units)"
                    " VALUES (:id, :email, :tz, :units)"
                    " ON CONFLICT (id) DO NOTHING"
                ),
                {
                    "id": str(settings.owner_user_id),
                    "email": settings.owner_email,
                    "tz": settings.owner_timezone,
                    "units": settings.owner_units,
                },
            )
        else:
            settings.owner_user_id = UUID(str(owner_id))
    scheduler_task = asyncio.create_task(_scheduled_sync_loop())
    try:
        yield
    finally:
        scheduler_task.cancel()
        with suppress(asyncio.CancelledError):
            await scheduler_task




app = FastAPI(
    title="COROS Core",
    description="Personal COROS health and performance analytics API",
    version="0.1.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://192.168.1.106:3000",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(sync_router, prefix="/api/sync", tags=["sync"])
app.include_router(zepp_router, prefix="/api/zepp", tags=["zepp"])
app.include_router(dashboard_router, prefix="/api/dashboard", tags=["dashboard"])
app.include_router(feeling_router, prefix="/api/feelings", tags=["feelings"])
app.include_router(activity_router, prefix="/api/activities", tags=["activities"])
app.include_router(ai_router, prefix="/api/ai", tags=["ai"])
app.include_router(settings_router, prefix="/api/settings", tags=["settings"])
app.include_router(training_plan_router, prefix="/api/training-plan", tags=["training-plan"])
app.include_router(auth_router, prefix="/auth", tags=["auth"])


@app.get("/api/health")
async def health_check() -> dict[str, str]:
    return {"status": "ok"}
