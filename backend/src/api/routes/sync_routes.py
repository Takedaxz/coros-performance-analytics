"""Sync routes: trigger API sync, stream progress via SSE, check sync history."""

import asyncio
import json
import logging
from collections.abc import AsyncGenerator, Callable
from datetime import UTC, datetime
from uuid import uuid4

import redis.asyncio as aioredis
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sse_starlette.sse import EventSourceResponse

from src.api.routes.zepp_routes import require_desktop_request
from src.config import get_settings
from src.db.credential_store import load_coros_credentials
from src.db.engine import async_session_factory, get_db_session
from src.db.models import SourceType, SyncEvent
from src.db.owner import get_owner_id
from src.sync.zepp import ZeppSyncError, sync_zepp, zepp_provider

router = APIRouter()
settings = get_settings()
logger = logging.getLogger(__name__)

# In-memory sync state for SSE broadcasting.
# Production would use Redis pub/sub; this works for single-user MVP.
_sync_events: dict[str, list[dict[str, str]]] = {}
# ponytail: process-local lock; replace with Redis only if multiple API workers are added.
_sync_lock = asyncio.Lock()
_active_sync_job_id: str | None = None


def _push_sync_event(job_id: str, event_type: str, data: str) -> None:
    """Append an event to the in-memory sync stream."""
    if job_id not in _sync_events:
        _sync_events[job_id] = []
    _sync_events[job_id].append({"event": event_type, "data": data})


async def _run_sync_job(
    job_id: str,
    days: int | None,
    on_event: Callable[[str, str], None] | None,
    *,
    has_coros: bool,
) -> None:
    global _active_sync_job_id

    from src.sync.sync_manager import run_sync

    zepp_days = None
    warning = None

    def progress(event: str, data: str) -> None:
        if on_event is not None and event == "progress":
            on_event(event, data)

    try:
        started_at = datetime.now(UTC).replace(tzinfo=None)
        user_id = get_owner_id()
        if zepp_provider():
            progress("progress", json.dumps({"stage": "zepp", "message": "Syncing Zepp…"}))
            try:
                async with async_session_factory.begin() as session:
                    imported_days = await sync_zepp(session, manual=on_event is not None)
                zepp_days = imported_days
                if zepp_days is None and on_event is not None:
                    warning = "Finish connecting Zepp in Settings."
            except ZeppSyncError as exc:
                warning = f"Zepp sync unavailable: {exc}"
                logger.warning("%s", warning)
            except ValidationError:
                warning = "Zepp returned invalid health data."
                logger.warning("%s", warning)
            except Exception:
                warning = "Zepp sync failed."
                logger.exception("zepp_sync_failed: job_id=%s", job_id)
        if not has_coros and zepp_days is None and warning is None:
            return

        async with async_session_factory() as session:
            result = None
            coros_error = None
            if has_coros:
                progress("progress", json.dumps({"message": "Syncing COROS…"}))
                try:
                    async with aioredis.from_url(
                        settings.redis_url, decode_responses=False
                    ) as redis:
                        result = await run_sync(
                            session,
                            user_id,
                            days=days,
                            on_event=progress,
                            redis=redis,
                            sync_event_id=job_id,
                        )
                except Exception:
                    logger.exception("coros_sync_failed: job_id=%s", job_id)
                    if result is None:
                        await session.rollback()
                        result = await session.get(SyncEvent, job_id)
                        coros_error = "COROS sync failed."
            if result is None:
                result = SyncEvent(
                    id=job_id,
                    user_id=user_id,
                    source_type=SourceType.API_OFFICIAL,
                    status="completed" if zepp_days is not None else "failed",
                    started_at=started_at,
                    records_upserted=0,
                )
                session.add(result)
            if zepp_days is not None:
                result.records_upserted = (result.records_upserted or 0) + zepp_days
                if result.status == "failed":
                    result.status = "completed"
                    if result.error_message:
                        result.error_message = f"COROS sync failed: {result.error_message}"
            result.error_message = (
                " • ".join(filter(None, (result.error_message, coros_error, warning))) or None
            )
            result.completed_at = datetime.now(UTC).replace(tzinfo=None)
            await session.commit()
        if on_event is not None:
            if result.status == "completed":
                on_event(
                    "complete",
                    json.dumps(
                        {
                            "message": "Sync complete",
                            "total_upserted": result.records_upserted,
                            "warning": result.error_message,
                        }
                    ),
                )
            else:
                on_event("error", json.dumps({"message": result.error_message or "Sync failed."}))
    except Exception:
        logger.exception("sync_job_failed: job_id=%s", job_id)
        if on_event is not None:
            on_event("error", json.dumps({"message": "Sync failed."}))
    finally:
        if _active_sync_job_id == job_id:
            _active_sync_job_id = None
        _sync_lock.release()


async def run_scheduled_sync() -> bool:
    """Run one scheduled sync, or skip when unavailable or already running."""
    if _sync_lock.locked():
        logger.info("scheduled_sync_skipped: sync already running")
        return False

    async with async_session_factory() as db:
        creds = await load_coros_credentials(db, settings.app_secret_key)
    has_coros = bool(creds or (settings.coros_email and settings.coros_password))
    if not has_coros and not zepp_provider():
        logger.info("scheduled_sync_skipped: no sync provider configured")
        return False

    if _sync_lock.locked():
        logger.info("scheduled_sync_skipped: sync started while checking credentials")
        return False
    await _sync_lock.acquire()
    await _run_sync_job(str(uuid4()), None, None, has_coros=has_coros)
    return True


def _utc_iso(value: datetime) -> str:
    """Serialize naive database timestamps as explicit UTC."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


@router.post("/now")
async def trigger_sync(
    days: int | None = Query(
        default=None,
        ge=1,
        le=3650,
        description="Activity days override; omit for an automatic incremental sync",
    ),
    db: AsyncSession = Depends(get_db_session),
    x_coros_desktop: str = Header(default=""),
) -> dict[str, str]:
    """Trigger an immediate API sync. Returns a job_id for SSE tracking."""
    has_zepp = zepp_provider() is not None
    if has_zepp:
        require_desktop_request(x_coros_desktop)
    creds = await load_coros_credentials(db, settings.app_secret_key)
    has_coros = bool(creds or (settings.coros_email and settings.coros_password))
    if not has_coros and not has_zepp:
        raise HTTPException(
            status_code=400,
            detail="Connect COROS or Zepp in Settings to sync.",
        )

    if _sync_lock.locked():
        raise HTTPException(status_code=409, detail="A sync is already running.")
    await _sync_lock.acquire()

    global _active_sync_job_id

    job_id = str(uuid4())
    _active_sync_job_id = job_id
    _sync_events[job_id] = []

    def _on_event(evt_type: str, evt_data: str) -> None:
        _push_sync_event(job_id, evt_type, evt_data)

    # dispatch in background
    asyncio.create_task(_run_sync_job(job_id, days, _on_event, has_coros=has_coros))

    return {"status": "accepted", "job_id": job_id}


@router.get("/stream")
async def sync_stream(
    job_id: str,
    db: AsyncSession = Depends(get_db_session),
) -> EventSourceResponse:
    """SSE stream for real-time sync progress updates."""

    async def event_generator() -> AsyncGenerator[dict[str, str], None]:
        sent_count = 0
        max_wait_s = 600  # 10 minutes timeout for large initial syncs
        waited_s = 0.0
        ping_counter = 0

        while waited_s < max_wait_s:
            events = _sync_events.get(job_id, [])
            while sent_count < len(events):
                evt = events[sent_count]
                sent_count += 1
                yield evt
                if evt["event"] in ("complete", "error"):
                    return

            # Fallback: check DB status in case of stream disconnect or reloads
            if waited_s >= 2.0 and _active_sync_job_id != job_id:
                res = await db.execute(select(SyncEvent).where(SyncEvent.id == job_id))
                se = res.scalar_one_or_none()
                if se and se.status == "completed":
                    yield {
                        "event": "complete",
                        "data": json.dumps(
                            {
                                "message": "Sync complete",
                                "total_upserted": se.records_upserted,
                                "warning": se.error_message,
                            }
                        ),
                    }
                    return
                elif se and se.status == "failed":
                    yield {
                        "event": "error",
                        "data": json.dumps({"message": se.error_message or "Sync failed."}),
                    }
                    return

            await asyncio.sleep(0.5)
            waited_s += 0.5
            ping_counter += 1

            # Send heartbeat ping every 10 seconds to prevent connection drops
            if ping_counter >= 20:
                ping_counter = 0
                yield {"event": "ping", "data": '{"ping": true}'}

        yield {"event": "error", "data": '{"message": "Sync stream timeout"}'}

    return EventSourceResponse(event_generator())


@router.get("/status")
async def sync_status(
    db: AsyncSession = Depends(get_db_session),
) -> dict[str, str | bool | None]:
    """Current sync configuration and last sync time."""
    result = await db.execute(
        select(SyncEvent)
        .where(SyncEvent.status.in_(["completed", "failed"]))
        .order_by(SyncEvent.completed_at.desc())
        .limit(1)
    )
    last = result.scalar_one_or_none()
    creds = await load_coros_credentials(db, settings.app_secret_key)
    api_enabled = bool(
        creds or (settings.coros_email and settings.coros_password) or zepp_provider()
    )
    return {
        "api_enabled": api_enabled,
        "is_syncing": _sync_lock.locked(),
        "active_job_id": _active_sync_job_id,
        "sync_interval_minutes": str(settings.sync_interval_minutes),
        "last_sync_at": _utc_iso(last.completed_at) if last and last.completed_at else "never",
        "last_sync_status": last.status if last else "none",
        "last_sync_error": last.error_message if last else None,
    }


@router.get("/events")
async def list_sync_events(
    db: AsyncSession = Depends(get_db_session),
) -> list[dict[str, str | int | None]]:
    """List recent sync events for audit trail."""
    result = await db.execute(select(SyncEvent).order_by(SyncEvent.started_at.desc()).limit(20))
    events = result.scalars().all()
    return [
        {
            "id": e.id,
            "source_type": e.source_type,
            "status": e.status,
            "records_upserted": e.records_upserted,
            "error_message": e.error_message,
            "started_at": e.started_at.isoformat() if e.started_at else None,
            "completed_at": e.completed_at.isoformat() if e.completed_at else None,
        }
        for e in events
    ]
