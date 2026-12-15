"""Read Zepp Advanced data for an account that supplied its own App Token.

Endpoint and field mappings adapted from ZeppBridge 3.4.1 (MIT).
See backend/licenses/ZeppBridge-MIT.txt.
"""

import base64
import re
from binascii import Error as BinAsciiError
from collections import Counter
from datetime import UTC, date, datetime, time, timedelta
from datetime import timezone as fixed_timezone
from itertools import groupby
from zoneinfo import ZoneInfo

import httpx
from pydantic import JsonValue, TypeAdapter

from src.config import get_settings

region_pattern = re.compile(r"(?:https://)?(api-mifit(?:-[a-z0-9]+)?\.(?:zepp|huami)\.com)/?")
record_adapter = TypeAdapter(dict[str, JsonValue])
HRV_PAGE_LIMIT = 1000


class ZeppSyncError(Exception):
    """An error that can be displayed without exposing Zepp account data."""


def direct_configured() -> bool:
    settings = get_settings()
    return bool(settings.zepp_app_token.get_secret_value())


def response_items(payload: JsonValue) -> list[dict[str, JsonValue]]:
    if isinstance(payload, dict):
        code = payload.get("code")
        if code is not None and code != 1:
            raise ZeppSyncError("Zepp rejected the data request.")
        payload = payload.get("data", payload)
    if isinstance(payload, dict):
        payload = next(
            (
                payload[key]
                for key in ("items", "records", "results", "list", "summary")
                if isinstance(payload.get(key), list)
            ),
            None,
        )
    if not isinstance(payload, list):
        raise ZeppSyncError("Zepp returned an unrecognized data response.")
    return [record_adapter.validate_python(item) for item in payload]


def _number(value: JsonValue) -> float | None:
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        try:
            number = float(value)
        except ValueError:
            return None
        if 0 <= number <= 1_000_000:
            return number
    return None


def _timestamp(raw: JsonValue) -> datetime | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        seconds = raw / 1000 if raw >= 100_000_000_000 else raw
        if 0 < seconds < 4_102_444_800:
            return datetime.fromtimestamp(seconds, UTC)
    if isinstance(raw, str):
        if raw.isdecimal():
            return _timestamp(int(raw))
        try:
            timestamp = datetime.fromisoformat(raw)
        except ValueError:
            return None
        return timestamp if timestamp.tzinfo else None
    return None


def _stage_minutes(sleep: dict[str, JsonValue]) -> dict[int, float]:
    stages = sleep.get("stage")
    totals: dict[int, float] = {}
    if isinstance(stages, list):
        for stage in stages:
            if not isinstance(stage, dict):
                continue
            mode = _number(stage.get("mode"))
            start = _number(stage.get("start"))
            stop = _number(stage.get("stop"))
            if mode is not None and start is not None and stop is not None and start <= stop:
                stage_id = round(mode)
                totals[stage_id] = totals.get(stage_id, 0) + stop - start + 1
    return totals


def _nap_records(
    sleep: dict[str, JsonValue], sleep_start: datetime, sleep_end: datetime
) -> list[dict[str, JsonValue]]:
    main_stages = sleep.get("stage")
    nap_stages = sleep.get("odd_stage")
    if not isinstance(main_stages, list) or not isinstance(nap_stages, list):
        return []
    main_starts = [
        start
        for stage in main_stages
        if isinstance(stage, dict)
        and type(start := stage.get("start")) is int
        and 0 <= start < 4320
    ]
    if not main_starts:
        return []

    # Both arrays count minutes from the same midnight. The main sleep timestamp
    # identifies that midnight even when the report is dated by its morning.
    anchor = sleep_start - timedelta(minutes=min(main_starts))
    by_minute: dict[int, int] = {}
    for stage in nap_stages:
        if not isinstance(stage, dict):
            continue
        start, stop, mode = stage.get("start"), stage.get("stop"), stage.get("mode")
        if type(start) is not int or type(stop) is not int or type(mode) is not int:
            continue
        if mode in (4, 5, 7, 8, 11) and 0 <= start <= stop < 4320:
            for minute in range(start, stop + 1):
                by_minute[minute] = mode

    naps: list[dict[str, JsonValue]] = []
    for _, group in groupby(enumerate(sorted(by_minute)), key=lambda pair: pair[1] - pair[0]):
        minutes = [minute for _, minute in group]
        nap_start = anchor + timedelta(minutes=minutes[0])
        nap_end = anchor + timedelta(minutes=minutes[-1] + 1)
        if nap_start < sleep_end and nap_end > sleep_start:
            continue
        counts = Counter(by_minute[minute] for minute in minutes)
        duration = len(minutes) - counts[7]
        if duration > 0:
            naps.append(
                {
                    "record_type": "sleep_session",
                    "source": "advanced",
                    "is_nap": True,
                    "calendar_date": nap_start.date().isoformat(),
                    "start_time": nap_start.isoformat(),
                    "end_time": nap_end.isoformat(),
                    "duration_minutes": duration,
                    "deep_minutes": counts[5],
                    "light_minutes": counts[4],
                    "rem_minutes": counts[8] + counts[11],
                    "awake_minutes": counts[7],
                }
            )
    return naps


def band_records(items: list[dict[str, JsonValue]]) -> list[dict[str, JsonValue]]:
    records: list[dict[str, JsonValue]] = []
    for item in items:
        encoded = item.get("summary")
        if encoded is None or encoded == "":
            continue
        if not isinstance(encoded, str):
            raise ZeppSyncError("Zepp returned an invalid band summary.")
        try:
            summary = record_adapter.validate_json(base64.b64decode(encoded.strip(), validate=True))
        except (BinAsciiError, ValueError) as exc:
            raise ZeppSyncError("Zepp returned an invalid band summary.") from exc
        sleep = summary.get("slp")
        activity = summary.get("stp")
        sleep = sleep if isinstance(sleep, dict) else {}
        activity = activity if isinstance(activity, dict) else {}
        day = item.get("date_time") or item.get("date") or item.get("dayId")
        if isinstance(day, str):
            for metric, raw in (
                ("resting_hr", sleep.get("rhr")),
                ("steps", activity.get("ttl")),
                ("active_calories", activity.get("cal")),
            ):
                value = _number(raw)
                if value is not None and (metric != "resting_hr" or 20 <= value <= 250):
                    records.append(
                        {
                            "record_type": "daily_metric",
                            "source": "advanced",
                            "date": day,
                            "metric": metric,
                            "value": value,
                        }
                    )
        start = _timestamp(sleep.get("st") or sleep.get("startTime") or sleep.get("start_time"))
        end = _timestamp(sleep.get("ed") or sleep.get("endTime") or sleep.get("end_time"))
        if start is None or end is None or start >= end:
            continue
        offset = summary.get("tz")
        if isinstance(offset, str) and re.fullmatch(r"[+-]?[0-9]{1,5}", offset.strip()):
            offset = int(offset)
        source_timezone = (
            fixed_timezone(timedelta(seconds=offset))
            if type(offset) is int and abs(offset) <= 18 * 3600 and offset % 900 == 0
            else None
        )
        if source_timezone is not None:
            start = start.astimezone(source_timezone)
            end = end.astimezone(source_timezone)
        stages = _stage_minutes(sleep)
        deep = _number(sleep.get("dp", sleep.get("deepMinutes", stages.get(5))))
        light = _number(sleep.get("lt", sleep.get("lightMinutes", stages.get(4))))
        rem_from_stages = stages.get(8, 0) + stages.get(11, 0) or None
        rem = _number(sleep.get("rm", sleep.get("remMinutes", sleep.get("rem", rem_from_stages))))
        awake = _number(sleep.get("wk", sleep.get("awakeMinutes", stages.get(7))))
        duration = _number(sleep.get("duration", sleep.get("durationMinutes")))
        if duration is None:
            span = (end - start).total_seconds() / 60
            staged = sum(value for value in (deep, light, rem) if value is not None)
            duration = max(0, span - awake) if awake is not None else staged or None
        records.append(
            {
                "record_type": "sleep_session",
                "source": "advanced",
                "calendar_date": day if isinstance(day, str) else None,
                "start_time": start.isoformat(),
                "end_time": end.isoformat(),
                "duration_minutes": duration,
                "deep_minutes": deep,
                "light_minutes": light,
                "rem_minutes": rem,
                "awake_minutes": awake,
            }
        )
        if source_timezone is not None:
            records.extend(_nap_records(sleep, start, end))
    return records


def hrv_records(items: list[dict[str, JsonValue]]) -> list[dict[str, JsonValue]]:
    records: list[dict[str, JsonValue]] = []
    for item in items:
        series = item.get("value")
        if not isinstance(series, dict):
            continue
        start = _timestamp(series.get("startTime"))
        samples = series.get("samples")
        if start is None or not isinstance(samples, list):
            continue
        for sample in samples:
            if not isinstance(sample, dict):
                continue
            value = _number(sample.get("hrv", sample.get("rmssd")))
            offset = sample.get("s", sample.get("offset", 0))
            if (
                value is not None
                and 1 <= value <= 400
                and type(offset) is int
                and 0 <= offset < 86_400_000
            ):
                records.append(
                    {
                        "record_type": "metric_sample",
                        "source": "advanced",
                        "metric": "hrv_rmssd",
                        "value": value,
                        "timestamp": (start + timedelta(milliseconds=offset)).isoformat(),
                    }
                )
    return records


async def _fetch(
    client: httpx.AsyncClient, path: str, params: dict[str, str]
) -> list[dict[str, JsonValue]]:
    try:
        response = await client.get(path, params=params)
        response.raise_for_status()
        return response_items(response.json())
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status in (401, 403):
            raise ZeppSyncError(
                "Zepp refused the App Token. Renew it and update the server."
            ) from exc
        raise ZeppSyncError(f"Zepp returned HTTP {status}.") from exc
    except (httpx.RequestError, ValueError) as exc:
        raise ZeppSyncError("Could not read the response from Zepp.") from exc


async def fetch_direct_records(
    start: date, end: date, timezone: ZoneInfo
) -> list[dict[str, JsonValue]]:
    settings = get_settings()
    host = region_pattern.fullmatch(settings.zepp_region_host.strip().lower())
    if host is None or not re.fullmatch(r"[0-9]+", settings.zepp_user_id):
        raise ZeppSyncError("Set your numeric ZEPP_USER_ID and HTTPS ZEPP_REGION_HOST.")
    token = settings.zepp_app_token.get_secret_value()
    if not re.fullmatch(r"[!-~]+", token):
        raise ZeppSyncError("ZEPP_APP_TOKEN contains invalid characters.")

    records: list[dict[str, JsonValue]] = []
    async with httpx.AsyncClient(
        base_url="https://" + host[1],
        headers={
            "apptoken": token,
            "appname": "com.huami.midong",
            "appplatform": "ios_phone",
            "v": "2.0",
            "vn": "10.2.5",
            "cv": "1722_10.2.5",
            "vb": "202604132257",
            "timezone": "UTC",
            "lang": "en",
        },
        timeout=30,
        trust_env=False,
        follow_redirects=False,
    ) as client:
        week_start = start
        while week_start <= end:
            week_end = min(end + timedelta(days=1), week_start + timedelta(days=7))
            bands = await _fetch(
                client,
                "/v1/data/band_data.json",
                {
                    "userid": settings.zepp_user_id,
                    "from_date": week_start.isoformat(),
                    "to_date": week_end.isoformat(),
                    "query_type": "detail",
                    "byteLength": "8",
                    "device_type": "0",
                },
            )
            records.extend(band_records(bands))
            events = await _fetch(
                client,
                "/v2/users/me/events",
                {
                    "eventType": "HRVRMSSD",
                    "subType": "real_data",
                    "reverse": "1",
                    "limit": str(HRV_PAGE_LIMIT),
                    "from": str(
                        int(datetime.combine(week_start, time.min, timezone).timestamp() * 1000)
                    ),
                    "to": str(
                        int(datetime.combine(week_end, time.min, timezone).timestamp() * 1000) - 1
                    ),
                },
            )
            if len(events) >= HRV_PAGE_LIMIT:
                raise ZeppSyncError("Zepp truncated an HRV response. No readings were written.")
            records.extend(hrv_records(events))
            week_start = week_end
    return records
