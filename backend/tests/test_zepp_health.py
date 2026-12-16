from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from src.api.routes.dashboard_routes import (
    _daily_recovery_score,
    _dashboard_sleep,
    _wellness_values,
)
from src.db.models import DailyHealth, SleepSession, ZeppHealthDay
from src.sync.zepp import DailyRecord, SleepRecord, normalize_days

DAY = date(2026, 12, 1)
OWNER_ID = "00000000-0000-0000-0000-000000000000"


def test_recovery_uses_prior_readings_from_the_same_source() -> None:
    zepp = {DAY: ZeppHealthDay(overnight_hrv_avg_ms=50)}
    coros = {
        DAY - timedelta(days=offset): DailyHealth(overnight_hrv_avg_ms=100)
        for offset in range(1, 8)
    }
    coros[DAY] = DailyHealth(overnight_hrv_avg_ms=100)
    assert _daily_recovery_score(DAY, coros, zepp) is None

    for offset in range(1, 8):
        zepp[DAY - timedelta(days=offset)] = ZeppHealthDay(overnight_hrv_avg_ms=41 + offset)

    assert _daily_recovery_score(DAY, coros, zepp) == 100.0


def test_terra_maps_only_requested_zepp_measurements() -> None:
    daily = DailyRecord.model_validate(
        {
            "metadata": {
                "start_time": "2026-12-01T00:00:00+07:00",
                "end_time": "2026-12-01T23:59:00+07:00",
            },
            "distance_data": {"steps": 0},
            "calories_data": {"total_burned_calories": 2100},
        }
    )
    night = SleepRecord.model_validate(
        {
            "metadata": {
                "start_time": "2026-11-30T23:00:00+07:00",
                "end_time": "2026-12-01T07:00:00+07:00",
                "is_nap": False,
            },
            "heart_rate_data": {"summary": {"resting_hr_bpm": 54, "avg_hrv_rmssd": 82}},
            "sleep_durations_data": {
                "asleep": {
                    "duration_asleep_state_seconds": 25000,
                    "duration_REM_sleep_state_seconds": 4900,
                },
            },
        }
    )
    rows = normalize_days(OWNER_ID, ZoneInfo("Asia/Bangkok"), [daily], [night, night])
    assert list(rows) == [DAY]
    record = rows[DAY]
    assert record["resting_hr_bpm"] == 54
    assert record["overnight_hrv_avg_ms"] == 82
    assert record["steps"] == 0
    assert record["active_calories_kcal"] is None
    assert len(record["sleep"]) == 1
    assert record["sleep"][0]["stage_rem_s"] == 4900


def test_zepp_value_wins_per_metric_including_zero_steps() -> None:
    zepp = ZeppHealthDay(
        date=DAY,
        steps=0,
        active_calories_kcal=90,
        resting_hr_bpm=54,
        overnight_hrv_avg_ms=82,
    )
    coros = DailyHealth(
        date=DAY, steps=1200, resting_hr_bpm=51, overnight_hrv_avg_ms=90, active_calories_kcal=80
    )
    assert _wellness_values(coros, zepp) == {
        "steps": 0,
        "active_calories_kcal": 90,
        "resting_hr_bpm": 54,
        "overnight_hrv_avg_ms": 82,
    }
    zepp.overnight_hrv_avg_ms = 0
    zepp.resting_hr_bpm = None
    zepp.active_calories_kcal = None
    assert _wellness_values(coros, zepp) == {
        "steps": 0,
        "active_calories_kcal": 80,
        "resting_hr_bpm": 51,
        "overnight_hrv_avg_ms": 90,
    }


def test_zepp_sleep_wins_and_coros_fills_missing_naps() -> None:
    coros = SleepSession(sleep_start=datetime(2026, 12, 1), duration_s=24000, is_nap=False)
    zepp = ZeppHealthDay(
        date=DAY,
        sleep=[{"sleep_start": "2026-12-01T00:00:00", "duration_s": 25000, "is_nap": False}],
    )
    assert _dashboard_sleep([coros], {DAY: zepp}) == zepp.sleep
    coros_nap = SleepSession(sleep_start=datetime(2026, 12, 1, 13), duration_s=1500, is_nap=True)
    assert [row["duration_s"] for row in _dashboard_sleep([coros, coros_nap], {DAY: zepp})] == [
        1500,
        25000,
    ]


async def test_zeppbridge_fetches_pages_and_only_uses_overnight_rmssd(monkeypatch) -> None:
    from functools import partial

    import httpx

    from src.sync import zepp

    sleep = {
        "record_type": "sleep_session",
        "source": "official",
        "start_time": "2026-11-30T23:00:00+07:00",
        "end_time": "2026-12-01T07:00:00+07:00",
        "duration_minutes": 420,
        "rem_minutes": 84,
    }
    daily = [
        {
            "record_type": "daily_metric",
            "source": "advanced",
            "date": str(DAY),
            "metric": name,
            "value": value,
        }
        for name, value in [
            ("steps", 0),
            ("resting_hr", 53),
            ("active_calories", 420),
            ("calories", 2000),
        ]
    ]
    samples = [
        {
            "record_type": "metric_sample",
            "source": "advanced",
            "metric": name,
            "timestamp": timestamp,
            "value": value,
        }
        for name, timestamp, value in [
            ("hrv_rmssd", "2026-11-30T23:20:00+07:00", 60),
            ("hrv_rmssd", "2026-12-01T02:00:00+07:00", 80),
            ("hrv_rmssd", "2026-12-01T12:00:00+07:00", 120),
            ("hrv", "2026-12-01T03:00:00+07:00", 150),
        ]
    ]

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "127.0.0.1"
        assert request.url.path == "/v1/records"
        assert request.headers["authorization"] == "Bearer local-test"
        if request.url.params.get("cursor") == "next":
            records, cursor = samples, None
        else:
            records, cursor = [sleep, *daily], "next"
        return httpx.Response(
            200,
            json={
                "records_version": "zeppbridge.records.v2",
                "next_cursor": cursor,
                "records": records,
            },
        )

    monkeypatch.setattr(
        zepp.httpx,
        "AsyncClient",
        partial(httpx.AsyncClient, transport=httpx.MockTransport(respond)),
    )
    zone = ZoneInfo("Asia/Bangkok")
    days, sessions = await zepp.fetch_bridge_records("local-test", date(2026, 11, 30), DAY, zone)
    row = normalize_days(OWNER_ID, zone, days, sessions)[DAY]
    assert row["resting_hr_bpm"] == 53
    assert row["steps"] == 0
    assert row["active_calories_kcal"] == 420
    assert row["overnight_hrv_avg_ms"] == 70
    assert row["sleep"][0]["duration_s"] == 25200
    assert row["sleep"][0]["stage_rem_s"] == 5040


async def test_direct_zepp_reads_band_and_hrv_without_zeppbridge(monkeypatch) -> None:
    import base64
    import json
    from functools import partial

    import httpx
    from pydantic import SecretStr

    from src.sync import zepp, zepp_direct

    settings = zepp_direct.get_settings()
    monkeypatch.setattr(settings, "zepp_app_token", SecretStr("personal-test"))
    monkeypatch.setattr(settings, "zepp_user_id", "12345")
    monkeypatch.setattr(settings, "zepp_region_host", "https://api-mifit-us3.zepp.com")
    start = datetime.fromisoformat("2026-11-30T23:00:00+07:00")
    end = datetime.fromisoformat("2026-12-01T07:00:00+07:00")
    summary = {
        "tz": "25200",
        "slp": {
            "st": int(start.timestamp()),
            "ed": int(end.timestamp()),
            "rhr": 52,
            "dp": 100,
            "lt": 220,
            "wk": 60,
            "stage": [{"mode": 8, "start": 1380, "stop": 1479}],
            "odd_stage": [
                {"mode": 4, "start": 2220, "stop": 2239},
                {"mode": 7, "start": 2240, "stop": 2244},
                {"mode": 5, "start": 2245, "stop": 2259},
                {"mode": 4, "start": 2340, "stop": 2369},
            ],
        },
        "stp": {"ttl": 0, "cal": 425},
    }
    paths = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api-mifit-us3.zepp.com"
        assert request.headers["apptoken"] == "personal-test"
        paths.append(request.url.path)
        if request.url.path == "/v1/data/band_data.json":
            assert request.url.params["userid"] == "12345"
            return httpx.Response(
                200,
                json={
                    "code": 1,
                    "data": [
                        {
                            "date_time": str(DAY),
                            "summary": base64.b64encode(json.dumps(summary).encode()).decode(),
                        }
                    ],
                },
            )
        assert request.url.params["eventType"] == "HRVRMSSD"
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "value": {
                            "startTime": int(start.timestamp()) * 1000,
                            "samples": [
                                {"s": 0, "hrv": 60},
                                {"s": 60000, "hrv": 80},
                                {"s": 14 * 3600_000, "hrv": 150},
                            ],
                        },
                    }
                ]
            },
        )

    monkeypatch.setattr(
        zepp_direct.httpx,
        "AsyncClient",
        partial(httpx.AsyncClient, transport=httpx.MockTransport(respond)),
    )
    zone = ZoneInfo("UTC")
    assert zepp.zepp_provider() == "direct"
    raw = await zepp_direct.fetch_direct_records(date(2026, 11, 30), DAY, zone)
    daily, sleep = zepp.zepp_records(raw, zone)
    row = normalize_days(OWNER_ID, zone, daily, sleep)[DAY]
    assert paths == ["/v1/data/band_data.json", "/v2/users/me/events"]
    assert row["resting_hr_bpm"] == 52
    assert row["steps"] == 0
    assert row["active_calories_kcal"] == 425
    assert row["overnight_hrv_avg_ms"] == 70
    assert row["sleep"][0]["duration_s"] == 420 * 60
    assert row["sleep"][0]["stage_rem_s"] == 100 * 60
    naps = [session for session in row["sleep"] if session["is_nap"]]
    assert [nap["sleep_start"] for nap in naps] == [
        "2026-12-01T13:00:00",
        "2026-12-01T15:00:00",
    ]
    assert [nap["duration_s"] for nap in naps] == [35 * 60, 30 * 60]
