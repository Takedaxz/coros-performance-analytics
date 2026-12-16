import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from src.api.routes import sync_routes
from src.db.models import SourceType, SyncEvent
from src.sync import sync_manager
from src.sync.zepp import ZeppSyncError


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("has_coros", "coros_error", "zepp_error", "expected_total"),
    [
        (True, None, None, 9),
        (True, "COROS unavailable", None, 4),
        (True, None, "Zepp unavailable", 5),
        (False, None, None, 4),
        (False, None, "Zepp unavailable", 0),
    ],
)
async def test_manual_job_reports_one_result_after_provider_commits(
    monkeypatch: pytest.MonkeyPatch,
    has_coros: bool,
    coros_error: str | None,
    zepp_error: str | None,
    expected_total: int,
) -> None:
    job_id = str(uuid4())
    owner_id = str(uuid4())
    session_factory = MagicMock()
    session = session_factory.return_value.__aenter__.return_value
    session.add = MagicMock()
    sync_zepp = AsyncMock(
        return_value=4, side_effect=ZeppSyncError(zepp_error) if zepp_error else None
    )
    monkeypatch.setattr(sync_routes, "async_session_factory", session_factory)
    monkeypatch.setattr(sync_routes, "get_owner_id", lambda: owner_id)
    monkeypatch.setattr(sync_routes, "zepp_provider", lambda: "direct")
    monkeypatch.setattr(sync_routes, "sync_zepp", sync_zepp)
    monkeypatch.setattr(sync_routes.aioredis, "from_url", MagicMock())

    result = SyncEvent(
        id=job_id,
        user_id=owner_id,
        source_type=SourceType.API_OFFICIAL,
        status="failed" if coros_error else "completed",
        records_upserted=0 if coros_error else 5,
        error_message=coros_error,
        started_at=datetime.now(UTC),
    )

    async def run_coros(db, user_id, *, days, on_event, redis, sync_event_id):
        session_factory.begin.return_value.__aexit__.assert_awaited_once()
        on_event("error" if coros_error else "complete", "{}")
        return result

    run_sync = AsyncMock(side_effect=run_coros)
    monkeypatch.setattr(sync_manager, "run_sync", run_sync)
    events: list[tuple[str, str]] = []
    lock = sync_routes._sync_lock
    await lock.acquire()

    def record_event(event: str, data: str) -> None:
        if event in ("complete", "error"):
            session.commit.assert_awaited_once()
        events.append((event, data))

    await sync_routes._run_sync_job(job_id, None, record_event, has_coros=has_coros)

    sync_zepp.assert_awaited_once_with(
        session_factory.begin.return_value.__aenter__.return_value, manual=True
    )
    assert run_sync.await_count == int(has_coros)
    assert not lock.locked()
    event, data = events[-1]
    assert [name for name, _ in events[:-1]] == ["progress"] * (1 + int(has_coros))
    payload = json.loads(data)
    if expected_total:
        assert event == "complete"
        assert payload["total_upserted"] == expected_total
        if error := coros_error or zepp_error:
            assert error in payload["warning"]
        else:
            assert payload["warning"] is None
    else:
        assert event == "error"
        assert zepp_error in payload["message"]
