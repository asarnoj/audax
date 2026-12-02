from datetime import date, datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from agent.calendar_write import KV_URL, CalendarWriter, WriteRefused, build_writer
from agent.db import Database
from agent.sources.calendar import CalendarConfig

CAL = "https://p01-caldav.example.com/123/calendars/abc-audax/"
APPLE = CalendarConfig("apple", "caldav", "mine", "https://caldav.example.com", "me", "pw", ("Hem",))


@pytest.fixture
async def db(tmp_path):
    d = Database(tmp_path / "t.db")
    await d.open()
    await d.kv_set(KV_URL, CAL)   # found once; discovery is the CalDAV library's
    yield d
    await d.close()


def writer(db, calls):
    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        return httpx.Response(201 if req.method == "PUT" else 204)

    return CalendarWriter(APPLE, "Audax", db, "Europe/Stockholm", transport=httpx.MockTransport(handler))


async def test_an_event_goes_into_audax_calendar_and_can_be_removed(db):
    calls = []
    w = writer(db, calls)
    uid = await w.add("Tenta DD2440", datetime(2027, 1, 14, 8, tzinfo=ZoneInfo("Europe/Stockholm")),
                      datetime(2027, 1, 14, 13, tzinfo=ZoneInfo("Europe/Stockholm")), "Sal Q1", "Från kursmejlet")
    [put] = calls
    assert put.method == "PUT" and str(put.url) == f"{CAL}{uid}.ics" and put.headers["if-none-match"] == "*"
    body = put.content.decode()
    assert "SUMMARY:Tenta DD2440" in body and "LOCATION:Sal Q1" in body and "DTSTART:20270114T070000Z" in body
    assert await w.remove(uid) and calls[-1].method == "DELETE"


async def test_a_date_alone_is_all_day(db):
    calls = []
    await writer(db, calls).add("Anmälan stänger", date(2026, 12, 10))
    assert "DTSTART;VALUE=DATE:20261210" in calls[0].content.decode() and "DTEND;VALUE=DATE:20261211" in calls[0].content.decode()


async def test_nothing_outside_its_own_events_in_its_own_calendar_can_be_written(db):
    calls = []
    w = writer(db, calls)
    with pytest.raises(WriteRefused):
        await w.remove("owners-own-event")
    async with w._client(CAL) as c:
        for method, url in (("PUT", "https://p01-caldav.example.com/123/calendars/home/audax-x.ics"),   # another calendar
                            ("PUT", f"{CAL}owners-event.ics"),   # not Audax's
                            ("PROPPATCH", f"{CAL}audax-x.ics"), ("GET", f"{CAL}audax-x.ics"),
                            ("DELETE", "https://evil.example/123/calendars/abc-audax/audax-x.ics")):
            with pytest.raises(WriteRefused):
                await c.request(method, url)
    assert calls == []


def test_the_writer_needs_a_caldav_source_and_is_read_back_with_it(tmp_path, monkeypatch):
    assert build_writer([APPLE], {"write": {"source": "apple", "name": "Audax"}}, None, "Europe/Stockholm") is not None
    assert build_writer([APPLE], {}, None, "Europe/Stockholm") is None
    assert build_writer([APPLE], {"write": {"source": "timeedit", "name": "Audax"}}, None, "Europe/Stockholm") is None

    from agent.sources import calendar

    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "sources.yaml").write_text(
        "calendars:\n  write: {source: apple, name: Audax}\n  sources:\n"
        "  - {id: apple, type: caldav, url: https://caldav.example.com, calendars_env: CALS}\n")
    monkeypatch.setattr("agent.config.INSTANCE", tmp_path)
    monkeypatch.setenv("CALS", "Hem")
    [apple], options = calendar.load_calendar_configs()
    assert apple.calendars == ("Hem", "Audax") and options["write"]["name"] == "Audax"
