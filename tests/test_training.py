import json
import math
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from cryptography.fernet import Fernet

from agent import health
from agent.db import Database
from agent.health import HOST, ROOT, SCOPES, HealthReader, KeyMissing, NotARead, seal, unseal
from agent.mail import ScopeError
from agent.tools import TurnContext, build_training_tools
from agent.training import Training, day_loads, recovery, week_against_month

TZ = ZoneInfo("Europe/Stockholm")


@pytest.fixture
async def db(tmp_path):
    d = Database(tmp_path / "t.db")
    await d.open()
    yield d
    await d.close()


def ymd(d: date) -> dict:
    return {"year": d.year, "month": d.month, "day": d.day}


def reader(scope=" ".join(SCOPES), fail=(), empty=False):
    """A small Google Health: 60 steady days, a run each day at 18:00 local, and a poor last night."""
    calls: list[httpx.Request] = []
    today = datetime.now(TZ).date()
    days = [today - timedelta(days=i) for i in range(60)]

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        if req.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "a", "expires_in": 3600, "scope": scope})
        assert req.url.host == HOST and req.headers["authorization"] == "Bearer a"
        kind = req.url.path.removeprefix(ROOT).split("/")[0]
        if kind in fail:
            return httpx.Response(500)
        if empty:
            return httpx.Response(200, json={})
        if kind == "heart-rate":
            ask = json.loads(req.content)
            assert ask["windowSize"] == "60s"
            at, end = (health.instant(ask["range"][k]) for k in ("startTime", "endTime"))
            assert end - at <= timedelta(days=14)
            out = []
            while at < end:
                bpm = 150 if at.astimezone(TZ).hour == 18 else 60
                out.append({"startTime": at.strftime("%Y-%m-%dT%H:%M:%SZ"), "heartRate": {"beatsPerMinuteAvg": bpm}})
                at += timedelta(minutes=1)
            return httpx.Response(200, json={"rollupDataPoints": out})
        points = {
            "daily-heart-rate-variability": lambda d: {"dailyHeartRateVariability": {"date": ymd(d), "averageHeartRateVariabilityMilliseconds": 30 if d == today else 60 + d.day % 3}},
            "daily-resting-heart-rate": lambda d: {"dailyRestingHeartRate": {"date": ymd(d), "beatsPerMinute": "58" if d == today else str(50 + d.day % 2)}},
            "daily-vo2-max": lambda d: {"dailyVo2Max": {"date": ymd(d), "vo2Max": 48.2}},
            "daily-respiratory-rate": lambda d: {"dailyRespiratoryRate": {"date": ymd(d), "breathsPerMinute": 18.0 if d == today else 14.0}},
            "daily-heart-rate-zones": lambda d: {"dailyHeartRateZones": {"date": ymd(d), "heartRateZones": [{"heartRateZoneType": "PEAK", "minBeatsPerMinute": "170", "maxBeatsPerMinute": "220"}]}},
            "sleep": lambda d: {"sleep": {"interval": {"endTime": f"{d}T05:00:00Z", "endUtcOffset": "3600s"}, "summary": {"minutesAsleep": "300" if d == today else "450"}}},
        }
        if kind == "exercise":
            y = today - timedelta(days=1)
            start = datetime(y.year, y.month, y.day, 18, tzinfo=TZ).astimezone(UTC)
            return httpx.Response(200, json={"dataPoints": [{"exercise": {
                "interval": {"startTime": start.isoformat(), "endTime": (start + timedelta(hours=1)).isoformat()},
                "activeDuration": "3000s", "displayName": "Weights", "splits": [{"activeDuration": "310s", "metricsSummary": {"distanceMillimeters": 1000000}}],
                "metricsSummary": {"averageHeartRateBeatsPerMinute": "150", "caloriesKcal": 400, "activeZoneMinutes": "70",
                                   "heartRateZoneDurations": {"moderateTime": "600s", "vigorousTime": "2400s"}}}},
                {"exercise": {"interval": {"startTime": (start - timedelta(days=7)).isoformat(), "endTime": (start - timedelta(days=7, hours=-1)).isoformat()},
                              "displayName": "Weights", "metricsSummary": {"averageHeartRateBeatsPerMinute": "141"}}}]})
        make = points.get(kind)
        if make is None:
            return httpx.Response(200, json={})
        # two pages, so paging is exercised
        page = 1 if req.url.params.get("pageToken") else 0
        body = {"dataPoints": [make(d) for d in (days[30:] if page else days[:30])]}
        return httpx.Response(200, json=body if page else {**body, "nextPageToken": "n"})

    return HealthReader("id", "secret", "refresh", transport=httpx.MockTransport(handler)), calls


# --- the window ----------------------------------------------------------------------------------

async def test_only_reads_of_the_owners_data_leave():
    r, calls = reader()
    async with r._client() as c:
        for method, url in (("POST", f"{ROOT}exercise/dataPoints"), ("PATCH", f"{ROOT}sleep/dataPoints/1"),
                            ("POST", f"{ROOT}exercise/dataPoints:batchDelete"), ("DELETE", f"{ROOT}sleep/dataPoints/1"),
                            ("GET", "https://evil.example/v4/users/me/dataTypes/sleep"), ("GET", "/v4/users/me/profile")):
            with pytest.raises(NotARead):
                await c.request(method, url)
    assert calls == []


async def test_a_token_that_can_do_more_or_less_is_refused():
    for scope in (" ".join(SCOPES) + " https://www.googleapis.com/auth/googlehealth.sleep.writeonly", next(iter(SCOPES))):
        with pytest.raises(ScopeError):
            await reader(scope=scope)[0].points("sleep", date(2026, 1, 1), date(2026, 1, 2))


async def test_points_follow_the_pages_and_filter_each_kind_its_own_way():
    r, calls = reader()
    assert len(await r.points("sleep", date(2026, 1, 1), date(2026, 2, 1))) == 60
    await r.points("daily-vo2-max", date(2026, 1, 1), date(2026, 2, 1))
    asked = [c.url.params["filter"] for c in calls if c.url.host == HOST]
    assert asked[0] == 'sleep.interval.civil_end_time >= "2026-01-01" AND sleep.interval.civil_end_time < "2026-02-01"'
    assert asked[-1].startswith('daily_vo2_max.date >= "2026-01-01"')


def test_the_token_is_only_read_encrypted(tmp_path):
    key = Fernet.generate_key()
    path = tmp_path / "health.key"
    sealed = seal("hemlig", key)
    assert "hemlig" not in sealed
    with pytest.raises(KeyMissing):
        unseal(sealed, path)
    path.write_bytes(key + b"\n")
    assert unseal(sealed, path) == "hemlig"
    with pytest.raises(KeyMissing):
        unseal("hemlig", path)   # in the clear: refused
    path.write_bytes(Fernet.generate_key())
    with pytest.raises(KeyMissing):
        unseal(sealed, path)


# --- the measures --------------------------------------------------------------------------------

def test_load_is_trimp_and_counts_easy_minutes_only_inside_a_session():
    start = datetime(2026, 5, 4, 10, tzinfo=UTC)
    hard = [(start + timedelta(minutes=i), 150.0) for i in range(60)]
    easy = [(start + timedelta(hours=3, minutes=i), 80.0) for i in range(60)]
    rest = {date(2026, 5, 4): 50.0}
    loads, minutes = day_loads(hard + easy, [], rest, 200, "male", TZ)
    x = 100 / 150
    assert loads[date(2026, 5, 4)] == pytest.approx(60 * x * 0.64 * math.exp(1.92 * x))
    assert minutes[date(2026, 5, 4)] == 120
    inside, _ = day_loads(hard + easy, [{"start": easy[0][0], "end": easy[-1][0] + timedelta(minutes=1)}], rest, 200, "male", TZ)
    assert inside[date(2026, 5, 4)] > loads[date(2026, 5, 4)]


def test_a_week_is_judged_against_measured_days_only():
    today = date(2026, 5, 31)
    days = [today - timedelta(days=i) for i in range(35)]
    loads = {d: (20.0 if i < 7 else 10.0) for i, d in enumerate(days)}
    assert week_against_month(loads, set(days), today)["ratio"] == pytest.approx(2)
    worn = set(days[:7]) | set(days[7:35:2])   # off half the time: the days without data are not zeros
    assert week_against_month({d: v for d, v in loads.items() if d in worn}, worn, today)["ratio"] == pytest.approx(2)
    assert week_against_month(loads, set(days[:15]), today) is None


def test_recovery_is_against_the_owners_own_usual():
    today = date(2026, 5, 31)
    past = [today - timedelta(days=i) for i in range(1, 29)]
    hrv, rest, sleep = {d: 60.0 + d.day % 3 for d in past}, {d: 50.0 for d in past}, {d: 450.0 for d in past}
    assert recovery(today, hrv, rest, sleep) is None   # nothing from last night
    usual = recovery(today, {**hrv, today: 61}, {**rest, today: 50}, {**sleep, today: 450})
    assert 45 <= usual["score"] <= 55
    poor = recovery(today, {**hrv, today: 40}, {**rest, today: 56}, {**sleep, today: 300})
    good = recovery(today, {**hrv, today: 75}, {**rest, today: 47}, {**sleep, today: 500})
    assert poor["score"] < 30 and good["score"] >= 65
    assert recovery(today, {today: 60, past[0]: 60}, {}, {}) is None   # too short a history


def test_a_gap_in_the_tracker_does_not_make_an_ordinary_change_look_big():
    today = date(2026, 5, 31)
    ago = lambda n: today - timedelta(days=n)
    lately = {ago(n): 61.0 for n in range(1, 11)}                       # ten alike nights, then the tracker lay in a drawer
    before = {ago(n): 58.0 + n % 9 for n in range(30, 50)}
    hrv = {ago(n): 60.0 for n in range(0, 11)}
    alone, wider = (recovery(today, hrv, {**r, today: 64.0}, {})["parts"]["resting heart rate"] for r in (lately, {**lately, **before}))
    assert alone < -2 and -1.5 < wider < 0
    assert recovery(today, hrv, {**lately, **{ago(n): 90.0 for n in range(61, 80)}, today: 61.0}, {})["parts"]["resting heart rate"] == 0   # too old to count


# --- the view and the tool ---------------------------------------------------------------------------

async def test_the_overview_has_the_five_measures_and_calls_them_estimates(db):
    t = Training(db, reader()[0])
    y = t.today() - timedelta(days=1)
    await t.log_session(y, "styrka", effort=7, details="knäböj 3×8 60 kg", body="öm axel")
    text = await t.overview()
    assert "own estimates" in text and "Could NOT" not in text
    assert "Recovery today: low;" in text and "give the word, not the figure" in text and f"today is {t.today():%a} {t.today()}" in text
    assert "last night 5 h 00 min" in text
    assert "Load, last 7 days" in text and "of usual" in text
    assert "Effort (how hard it felt × minutes), last 7 days: 350" in text   # 7 × the tracker's 50 minutes
    assert "Weights, 50 min, average pulse 150" in text and "knäböj 3×8 60 kg · body: öm axel" in text
    assert "VO2 max" in text and "breathing rate 18.0" in text
    assert "a general figure" in text   # a peak zone that ends at 220 is not a person's max


async def test_what_could_not_be_read_is_said_and_never_a_zero(db):
    text = await Training(db, reader(fail=("heart-rate", "daily-heart-rate-variability"))[0]).overview()
    assert "Could NOT be read right now: hrv, pulse" in text and "Load: can't be worked out" in text
    empty = await Training(db, reader(empty=True)[0]).overview()
    assert "Recovery today: can't be told" in empty


async def test_a_token_problem_is_an_error_not_an_empty_overview(db):
    with pytest.raises(ScopeError):
        await Training(db, reader(scope="x")[0]).overview()


async def test_ours_are_fitted_to_the_apps_values(db):
    t = Training(db, reader()[0])
    before = await t.overview()
    assert "cardio_load not fitted yet, 0" in before
    for i in range(1, 4):
        await t.app_value(t.today() - timedelta(days=i), "cardio_load", 50)
    text = await t.overview()
    assert "cardio_load fitted to 3" in text and "Load, last 7 days: 3" in text   # six or seven days of about 50
    with pytest.raises(ValueError):
        await t.app_value(t.today(), "cardio_load", 50)   # the day isn't over
    await t.app_value(t.today(), "readiness", 71)
    assert "told by the owner: 71" in await t.overview()
    await t.configure(max_hr=195)
    assert (await db.fetchone("SELECT count(*) AS n FROM training_log WHERE kind = 'cardio_load' AND ours IS NOT NULL"))["n"] == 0


async def test_nothing_measured_is_stored(db):
    t = Training(db, reader()[0])
    await t.overview()
    assert not await db.fetchall("SELECT * FROM training_log")


async def test_the_tool_logs_refuses_and_removes(db, monkeypatch):
    from agent import tools

    captured = {}
    monkeypatch.setattr(tools, "create_sdk_mcp_server", lambda name, version="1.0.0", tools=None: captured.update({t.name: t for t in tools}) or {})
    t = Training(db, reader(scope="x")[0])
    _, names = build_training_tools(t, TurnContext(message_row_id=5))
    assert names == ["mcp__health__training"]
    call = captured["training"].handler
    ok = await call({"action": "log", "activity": "löpning", "minutes": 30})
    assert "Logged as [1]" in ok["content"][0]["text"] and "how hard it felt" in ok["content"][0]["text"]
    assert (await db.fetchone("SELECT message_id FROM training_log"))["message_id"] == 5
    tomorrow = str(t.today() + timedelta(days=1))
    for bad in ({"action": "log", "activity": "x", "effort": 11}, {"action": "log", "activity": "x", "minutes": 0}, {"action": "log"},
                {"action": "log", "activity": "x", "day": tomorrow}, {"action": "log", "activity": "x", "day": "i går"},
                {"action": "app_value", "measure": "readiness", "value": 400}, {"action": "app_value", "measure": "readiness"},
                {"action": "settings"}, {"action": "settings", "max_hr": 20}, {"action": "remove", "id": 99}, {"action": "place", "place": "x"}, {"action": "remove_place", "place": "x"},
                {"action": "overview"}):
        assert (await call(bad)).get("is_error"), bad   # the last: a wrong token is an error, not an empty answer
    assert not (await call({"action": "remove", "id": 1})).get("is_error")
    assert not await db.fetchall("SELECT * FROM training_log")


async def test_a_place_keeps_its_equipment_and_a_correction_replaces_it(db):
    t = Training(db, reader(empty=True)[0])
    assert "no place saved yet" in await t.overview()
    assert not await t.place("Parkens utegym", "bänkpress 20 och 40 kg (obekräftat)")
    assert await t.place("parkens utegym", "bänkpress 25 och 45 kg, dips")   # the same place, whatever the case
    text = await t.overview()
    assert "bänkpress 25 och 45 kg, dips" in text and "obekräftat" not in text
    with pytest.raises(ValueError):
        await t.place("Parkens utegym", " ")
    assert await t.remove_place("Parkens Utegym") and not await t.remove_place("Parkens utegym")


async def test_history_joins_the_tracker_and_the_log_and_follows_an_exercise(db):
    r, calls = reader()
    t = Training(db, r)
    y = t.today() - timedelta(days=1)
    await t.log_session(y, "styrka", effort=7, details="knäböj 3×8 60 kg")
    await t.log_session(t.today() - timedelta(days=30), "styrka", details="bänkpress 40 kg")
    text = await t.history()
    assert f"- [t] {y:%a} {y} 18:00 Weights, 50 min" in text and "knäböj" in text and "bänkpress" in text
    asked = next(c.url.params["filter"] for c in calls if c.url.host == HOST)
    assert f'>= "{t.today() - timedelta(days=90)}"' in asked
    text = await t.history(find="Knäböj")
    assert "knäböj" in text and "bänkpress" not in text and "Weights" in text   # that day's session comes along
    assert "What there is in the period: Weights, styrka" in await t.history(find="simning")
    with pytest.raises(ValueError):
        await t.history(t.today(), y)


async def test_a_session_shows_how_it_went_against_the_last_ones(db):
    t = Training(db, reader()[0])
    y = t.today() - timedelta(days=1)
    await t.log_session(y, "styrka", effort=7, body="pigg")
    text = await t.session(y)
    assert "400 kcal" in text and "moderate 10, vigorous 40" in text and "1.00 km 5:10" in text
    assert "highest minute 150, average by fifth of the session 150, 150" in text
    assert "Earlier Weights:" in text and "average pulse 141" in text and "body: pigg" in text
    assert "Nothing recorded" in await t.session(t.today())
    assert "couldn't be read right now" in await Training(db, reader(fail=("heart-rate",))[0]).session(y)


async def test_how_to_plan_comes_with_the_overview_and_not_in_the_chats_instructions(db, monkeypatch):
    from agent import tools
    from agent.prompts import prompt

    captured = {}
    monkeypatch.setattr(tools, "create_sdk_mcp_server", lambda name, version="1.0.0", tools=None: captured.update({t.name: t for t in tools}) or {})
    for scope, fails in ((" ".join(SCOPES), False), ("x", True)):   # also when the data can't be read
        build_training_tools(Training(db, reader(scope=scope)[0]), TurnContext())
        r = await captured["training"].handler({"action": "overview"})
        text = r["content"][0]["text"]
        assert "no place saved yet" in text   # said outright, so nobody plans for equipment nobody has listed
        assert bool(r.get("is_error")) == fails and "Never plan through it" in text and "{owner" not in text
    assert "Never plan through it" not in prompt("chat") and "`training` first" in prompt("chat")


async def test_a_runs_transcript_leaves_out_what_the_tracker_measured(tmp_path, monkeypatch):
    from claude_agent_sdk import AssistantMessage, ToolResultBlock, ToolUseBlock, UserMessage

    from agent import claude_gate
    from agent.claude_gate import ClaudeTask, Priority, sdk_runner

    async def fake_query(prompt, options):
        for i, name in (("1", "mcp__health__training"), ("2", "mcp__agent__lookup")):
            yield AssistantMessage(content=[ToolUseBlock(id=i, name=name, input={"action": "overview"})], model="m")
            yield UserMessage(content=[ToolResultBlock(tool_use_id=i, content=f"secret {i}")])

    monkeypatch.setattr(claude_gate, "query", fake_query)
    r = await sdk_runner(ClaudeTask(kind="chat", prompt="x", priority=Priority.CHAT), tmp_path, lambda info: None)
    kept = json.dumps(r.transcript)
    assert "secret 1" not in kept and "secret 2" in kept
