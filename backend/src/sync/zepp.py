"""Pull Zepp wellness data for the desktop app."""

from datetime import UTC, date, datetime, time, timedelta
from secrets import token_urlsafe
from statistics import fmean
from typing import Annotated, TypedDict, cast
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx
from pydantic import AliasChoices, AwareDatetime, BaseModel, Field, JsonValue
from sqlalchemy import case, func
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import get_settings
from src.db.models import ZeppConnection, ZeppHealthDay
from src.db.owner import get_owner_id
from src.sync.zepp_direct import ZeppSyncError as ZeppSyncError
from src.sync.zepp_direct import direct_configured, fetch_direct_records

TERRA_URL = "https://api.tryterra.co/v2/"
ZEPPBRIDGE_URL = "http://127.0.0.1:43921"

HeartMetric = Annotated[float, Field(strict=True, ge=0, le=1000, allow_inf_nan=False)]
NonNegative = Annotated[float, Field(strict=True, ge=0, le=1_000_000, allow_inf_nan=False)]


class TerraUser(BaseModel):
    user_id: UUID
    provider: str
    reference_id: str | None = None
    active: bool = False


class Metadata(BaseModel):
    start_time: AwareDatetime
    end_time: AwareDatetime
    summary_id: str | None = None
    is_nap: bool | None = None
    calendar_date: date | None = None

    @property
    def valid_interval(self) -> bool:
        return self.start_time < self.end_time


class HeartRateSummary(BaseModel):
    resting_hr_bpm: HeartMetric | None = None
    avg_hrv_rmssd: HeartMetric | None = None

    @property
    def resting_hr(self) -> int | None:
        hr = self.resting_hr_bpm
        return round(hr) if hr is not None and 0 < round(hr) <= 250 else None


class HeartRate(BaseModel):
    summary: HeartRateSummary | None = None


class Distance(BaseModel):
    steps: NonNegative | None = None


class Calories(BaseModel):
    net_activity_calories: NonNegative | None = None


class Asleep(BaseModel):
    duration_asleep_state_seconds: NonNegative | None = None
    duration_deep_sleep_state_seconds: NonNegative | None = None
    duration_light_sleep_state_seconds: NonNegative | None = None
    duration_rem_sleep_state_seconds: NonNegative | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "duration_rem_sleep_state_seconds", "duration_REM_sleep_state_seconds"
        ),
    )


class Awake(BaseModel):
    duration_awake_state_seconds: NonNegative | None = None


class Durations(BaseModel):
    asleep: Asleep | None = None
    awake: Awake | None = None


class DailyRecord(BaseModel):
    metadata: Metadata
    heart_rate_data: HeartRate | None = None
    distance_data: Distance | None = None
    calories_data: Calories | None = None

    @property
    def resting_hr(self) -> int | None:
        summary = self.heart_rate_data.summary if self.heart_rate_data else None
        return summary.resting_hr if summary else None


class SleepRecord(BaseModel):
    metadata: Metadata
    heart_rate_data: HeartRate | None = None
    sleep_durations_data: Durations | None = None

    @property
    def overnight_hrv(self) -> float | None:
        summary = self.heart_rate_data.summary if self.heart_rate_data else None
        return (summary.avg_hrv_rmssd or None) if summary else None


class DailyResponse(BaseModel):
    user: TerraUser
    data: list[DailyRecord]


class SleepResponse(BaseModel):
    user: TerraUser
    data: list[SleepRecord]


class BridgePage(BaseModel):
    records_version: str
    records: list[dict[str, JsonValue]]
    next_cursor: str | None = None


class BridgeDailyMetric(BaseModel):
    date: date
    metric: str
    value: NonNegative


class BridgeSleep(BaseModel):
    sleep_id: str | int | None = None
    start_time: AwareDatetime
    end_time: AwareDatetime
    is_nap: bool | None = None
    calendar_date: date | None = None
    duration_minutes: NonNegative | None = None
    deep_minutes: NonNegative | None = None
    light_minutes: NonNegative | None = None
    rem_minutes: NonNegative | None = None
    awake_minutes: NonNegative | None = None


class BridgeHrvSample(BaseModel):
    timestamp: AwareDatetime
    value: HeartMetric


class ZeppDay(TypedDict):
    user_id: str
    date: date
    resting_hr_bpm: int | None
    overnight_hrv_avg_ms: float | None
    steps: int | None
    active_calories_kcal: int | None
    sleep: list[dict[str, str | int | bool | None]]


def normalize_days(
    owner_id: str, timezone: ZoneInfo, daily: list[DailyRecord], sleep: list[SleepRecord]
) -> dict[date, ZeppDay]:
    days: dict[date, ZeppDay] = {}
    for activity_day in sorted(daily, key=lambda record: record.metadata.end_time):
        if not activity_day.metadata.valid_interval:
            continue
        day = activity_day.metadata.start_time.astimezone(timezone).date()
        row = days.setdefault(
            day,
            {
                "date": day,
                "user_id": owner_id,
                "resting_hr_bpm": None,
                "overnight_hrv_avg_ms": None,
                "steps": None,
                "active_calories_kcal": None,
                "sleep": [],
            },
        )
        steps = activity_day.distance_data.steps if activity_day.distance_data else None
        kcal = (
            activity_day.calories_data.net_activity_calories if activity_day.calories_data else None
        )
        row["resting_hr_bpm"] = activity_day.resting_hr
        row["steps"] = round(steps) if steps is not None else None
        row["active_calories_kcal"] = round(kcal) if kcal is not None else None

    # Deduplicate sessions before selecting the main night's HRV.
    sessions = {
        record.metadata.summary_id or record.metadata.start_time: record for record in sleep
    }
    # Prefer the longest session's measurements on split nights.
    longest_first = sorted(
        sessions.values(),
        key=lambda record: (
            record.metadata.end_time - record.metadata.start_time,
            record.metadata.start_time,
        ),
        reverse=True,
    )
    for record in longest_first:
        if not record.metadata.valid_interval:
            continue
        start = record.metadata.start_time
        is_nap = record.metadata.is_nap is True
        if record.metadata.calendar_date is None:
            start = start.astimezone(timezone)
            day = start.date() if is_nap else record.metadata.end_time.astimezone(timezone).date()
        else:
            day = record.metadata.calendar_date
        row = days.setdefault(
            day,
            {
                "date": day,
                "user_id": owner_id,
                "resting_hr_bpm": None,
                "overnight_hrv_avg_ms": None,
                "steps": None,
                "active_calories_kcal": None,
                "sleep": [],
            },
        )
        durations = record.sleep_durations_data
        asleep = durations.asleep if durations else None
        awake = durations.awake if durations else None
        seconds = round(asleep.duration_asleep_state_seconds or 0) if asleep else 0
        if not is_nap:
            if row["overnight_hrv_avg_ms"] is None:
                row["overnight_hrv_avg_ms"] = record.overnight_hrv
            summary = record.heart_rate_data.summary if record.heart_rate_data else None
            if row["resting_hr_bpm"] is None and summary:
                row["resting_hr_bpm"] = summary.resting_hr
        if seconds > 0 and asleep is not None:
            # COROS labels main sleep by its wake date in the dashboard.
            row["sleep"].append(
                {
                    "sleep_start": day.isoformat() + "T00:00:00"
                    if not is_nap
                    else start.replace(tzinfo=None).isoformat(),
                    "duration_s": seconds,
                    "is_nap": is_nap,
                    "stage_deep_s": round(asleep.duration_deep_sleep_state_seconds)
                    if asleep.duration_deep_sleep_state_seconds is not None
                    else None,
                    "stage_light_s": round(asleep.duration_light_sleep_state_seconds)
                    if asleep.duration_light_sleep_state_seconds is not None
                    else None,
                    "stage_rem_s": round(asleep.duration_rem_sleep_state_seconds)
                    if asleep.duration_rem_sleep_state_seconds is not None
                    else None,
                    "stage_awake_s": round(awake.duration_awake_state_seconds)
                    if awake and awake.duration_awake_state_seconds is not None
                    else None,
                    "sleep_quality_vendor": None,
                }
            )
    return days


def zepp_records(
    records: list[dict[str, JsonValue]], timezone: ZoneInfo
) -> tuple[list[DailyRecord], list[SleepRecord]]:
    daily_metrics: dict[date, dict[str, float]] = {}
    sleep_sessions: list[BridgeSleep] = []
    hrv_samples: dict[datetime, float] = {}
    for record in records:
        if record.get("source") not in ("official", "advanced", "mixed"):
            continue
        match record.get("record_type"):
            case "daily_metric" if record.get("metric") in (
                "resting_hr",
                "steps",
                "active_calories",
            ):
                metric = BridgeDailyMetric.model_validate(record)
                daily_metrics.setdefault(metric.date, {})[metric.metric] = metric.value
            case "sleep_session":
                sleep_sessions.append(BridgeSleep.model_validate(record))
            case "metric_sample" if record.get("metric") == "hrv_rmssd":
                sample = BridgeHrvSample.model_validate(record)
                if sample.value > 0:
                    hrv_samples[sample.timestamp] = sample.value

    daily = [
        DailyRecord(
            metadata=Metadata(
                start_time=datetime.combine(day, time.min, tzinfo=timezone),
                end_time=datetime.combine(day + timedelta(days=1), time.min, tzinfo=timezone),
            ),
            heart_rate_data=HeartRate(
                summary=HeartRateSummary(resting_hr_bpm=values.get("resting_hr"))
            ),
            distance_data=Distance(steps=values.get("steps")),
            calories_data=Calories(net_activity_calories=values.get("active_calories")),
        )
        for day, values in daily_metrics.items()
    ]
    sleep = []
    for session in sleep_sessions:
        overnight = [
            value
            for timestamp, value in hrv_samples.items()
            if session.start_time <= timestamp < session.end_time and not session.is_nap
        ]
        sleep.append(
            SleepRecord(
                metadata=Metadata(
                    start_time=session.start_time,
                    end_time=session.end_time,
                    summary_id=str(session.sleep_id) if session.sleep_id is not None else None,
                    is_nap=session.is_nap,
                    calendar_date=session.calendar_date,
                ),
                heart_rate_data=HeartRate(
                    summary=HeartRateSummary(avg_hrv_rmssd=fmean(overnight) if overnight else None)
                ),
                sleep_durations_data=Durations(
                    asleep=Asleep(
                        duration_asleep_state_seconds=_minutes_to_seconds(session.duration_minutes),
                        duration_deep_sleep_state_seconds=_minutes_to_seconds(session.deep_minutes),
                        duration_light_sleep_state_seconds=_minutes_to_seconds(
                            session.light_minutes
                        ),
                        duration_rem_sleep_state_seconds=_minutes_to_seconds(session.rem_minutes),
                    ),
                    awake=Awake(
                        duration_awake_state_seconds=_minutes_to_seconds(session.awake_minutes),
                    ),
                ),
            )
        )
    return daily, sleep


def _minutes_to_seconds(minutes: float | None) -> float | None:
    return minutes * 60 if minutes is not None else None


async def fetch_bridge_records(
    token: str, start: date, end: date, timezone: ZoneInfo
) -> tuple[list[DailyRecord], list[SleepRecord]]:
    params = {
        "from": start.isoformat(),
        "to": end.isoformat(),
        "types": "sleep,activity,hrv_rmssd",
        "detail": "full",
        "limit": "2000",
    }
    records: list[dict[str, JsonValue]] = []
    async with httpx.AsyncClient(
        base_url=ZEPPBRIDGE_URL,
        headers={"Authorization": f"Bearer {token}"},
        timeout=10,
        trust_env=False,
    ) as client:
        try:
            for _ in range(64):
                response = await client.get("/v1/records", params=params)
                response.raise_for_status()
                page = BridgePage.model_validate_json(response.content)
                if page.records_version != "zeppbridge.records.v2":
                    raise ZeppSyncError("This ZeppBridge records version is unsupported.")
                records.extend(page.records)
                if not page.next_cursor:
                    return zepp_records(records, timezone)
                params["cursor"] = page.next_cursor
        except httpx.HTTPStatusError as exc:
            raise ZeppSyncError(
                f"ZeppBridge rejected the request (HTTP {exc.response.status_code})."
            ) from exc
        except httpx.RequestError as exc:
            raise ZeppSyncError("Could not reach the ZeppBridge Local API on this Mac.") from exc
    raise ZeppSyncError("ZeppBridge returned too many pages.")


def terra_configured() -> bool:
    settings = get_settings()
    return bool(settings.terra_dev_id and settings.terra_api_key)


def zepp_provider() -> str | None:
    if direct_configured():
        return "direct"
    if get_settings().zeppbridge_api_token:
        return "zeppbridge"
    return "terra" if terra_configured() else None


def terra_client() -> httpx.AsyncClient:
    settings = get_settings()
    return httpx.AsyncClient(
        base_url=TERRA_URL,
        headers={"dev-id": settings.terra_dev_id, "x-api-key": settings.terra_api_key},
        timeout=30,
    )


async def terra_json(
    client: httpx.AsyncClient,
    path: str,
    *,
    params: dict[str, str] | None = None,
    payload: dict[str, str] | None = None,
    allow_missing: bool = False,
) -> JsonValue:
    try:
        response = await client.request(
            "POST" if payload is not None else "GET", path, params=params, json=payload
        )
        if allow_missing and response.status_code == 404:
            return []
        response.raise_for_status()
        return cast("JsonValue", response.json())
    except httpx.HTTPStatusError as exc:
        raise ZeppSyncError(f"Terra rejected {path} (HTTP {exc.response.status_code}).") from exc
    except (httpx.RequestError, ValueError) as exc:
        raise ZeppSyncError(f"Could not read the Terra {path} response.") from exc


async def fetch_terra_records(
    connection: ZeppConnection, start: date, today: date
) -> tuple[str, list[DailyRecord], list[SleepRecord]] | None:
    async with terra_client() as client:
        reference = connection.reference_id
        if connection.terra_user_id is None:
            response = await terra_json(
                client, "userInfo", params={"reference_id": reference}, allow_missing=True
            )
            if isinstance(response, dict):
                response = response.get("users", response.get("user"))
                if isinstance(response, dict):
                    response = [response]
            if not isinstance(response, list):
                raise ZeppSyncError("Terra returned an invalid connection response.")
            users = [
                user
                for item in response
                if item is not None
                if (user := TerraUser.model_validate(item)).active
                and user.reference_id == reference
                and user.provider == "ZEPP"
            ]
            if not users:
                return None
            if len(users) != 1:
                raise ZeppSyncError("More than one Zepp account is linked to this connection.")
            user_id = str(users[0].user_id)
        else:
            user_id = connection.terra_user_id

        params = {
            "user_id": user_id,
            "start_date": (start - timedelta(days=1)).isoformat(),
            "end_date": today.isoformat(),
            "to_webhook": "false",
            "with_samples": "false",
        }
        daily_response = await terra_json(client, "daily", params=params)
        sleep_response = await terra_json(client, "sleep", params=params)

    daily = DailyResponse.model_validate(daily_response)
    sleep = SleepResponse.model_validate(sleep_response)
    for user in (daily.user, sleep.user):
        if str(user.user_id) != user_id or user.provider != "ZEPP":
            raise ZeppSyncError("Terra returned records for a different connection.")
    return user_id, daily.data, sleep.data


async def sync_zepp(db: AsyncSession, *, manual: bool = False) -> int | None:
    provider = zepp_provider()
    if provider is None:
        return None
    owner_id = get_owner_id()
    connection = await db.get(ZeppConnection, owner_id, with_for_update=True)
    if connection is None and provider != "terra":
        await db.execute(
            insert(ZeppConnection)
            .values(user_id=owner_id, reference_id=token_urlsafe(32))
            .on_conflict_do_nothing(index_elements=[ZeppConnection.user_id])
        )
        connection = await db.get(ZeppConnection, owner_id, with_for_update=True)
    if connection is None:
        return None
    now = datetime.now(UTC)
    if (
        not manual
        and connection.last_sync_at
        and now - connection.last_sync_at < timedelta(hours=1)
    ):
        return None

    timezone = ZoneInfo(get_settings().owner_timezone)
    today = now.astimezone(timezone).date()
    start = today - timedelta(days=30 if provider == "direct" else 28)
    if connection.last_sync_at and not manual:
        last_day = connection.last_sync_at.astimezone(timezone).date()
        start = max(start, last_day - timedelta(days=2))
    if provider == "direct":
        direct = await fetch_direct_records(start - timedelta(days=1), today, timezone)
        daily, sleep = zepp_records(direct, timezone)
    elif provider == "zeppbridge":
        daily, sleep = await fetch_bridge_records(
            get_settings().zeppbridge_api_token,
            start - timedelta(days=1),
            today,
            timezone,
        )
    else:
        fetched = await fetch_terra_records(connection, start, today)
        if fetched is None:
            return None
        connection.terra_user_id, daily, sleep = fetched

    records = normalize_days(owner_id, timezone, daily, sleep)
    rows = [row for day, row in records.items() if start <= day <= today]
    if rows:
        statement = insert(ZeppHealthDay).values(rows)
        await db.execute(
            statement.on_conflict_do_update(
                index_elements=[ZeppHealthDay.user_id, ZeppHealthDay.date],
                set_={
                    "steps": func.coalesce(statement.excluded.steps, ZeppHealthDay.steps),
                    "active_calories_kcal": func.coalesce(
                        statement.excluded.active_calories_kcal,
                        ZeppHealthDay.active_calories_kcal,
                    ),
                    "overnight_hrv_avg_ms": func.coalesce(
                        statement.excluded.overnight_hrv_avg_ms,
                        ZeppHealthDay.overnight_hrv_avg_ms,
                    ),
                    "resting_hr_bpm": func.coalesce(
                        statement.excluded.resting_hr_bpm,
                        ZeppHealthDay.resting_hr_bpm,
                    ),
                    "sleep": case(
                        (
                            func.json_array_length(statement.excluded.sleep) > 0,
                            statement.excluded.sleep,
                        ),
                        else_=ZeppHealthDay.sleep,
                    ),
                },
            )
        )
    connection.last_sync_at = now
    return len(rows)
