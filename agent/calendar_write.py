"""Audax's own calendar: what the owner said yes to goes into a calendar of its own, never into theirs.

The owner's CalDAV password (an app password, at Apple) can write in every calendar they have, so the limit is
here. Finding the calendar, and making it the first time, is all the CalDAV library does. Every write after that
goes through `_client()`, which refuses anything but a PUT or DELETE of an event Audax made itself
(`audax-*.ics`) inside that one calendar's address, before it leaves the Pi. Nothing in the owner's other
calendars can be created, changed or removed.

Config, in the instance's sources.yaml:
    calendars:
      write: {source: <id of a caldav source>, name: Audax}
The calendar is read back like the source's others, so what Audax added shows in the schedule.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse

import httpx
from icalendar import Calendar, Event

from agent.sources.calendar import CalendarConfig

log = logging.getLogger(__name__)

KV_URL = "calendar.write.url"
PREFIX = "audax-"


class WriteRefused(RuntimeError):
    pass


class CalendarWriter:
    def __init__(self, config: CalendarConfig, name: str, db, tz: str, transport: httpx.AsyncBaseTransport | None = None):
        self.config, self.name, self.db, self.tz = config, name, db, tz
        self._transport = transport  # tests
        self._url: str | None = None

    async def url(self) -> str:
        """The calendar's address: found once (made if missing) and kept, so later writes don't depend on discovery."""
        if self._url:
            return self._url
        self._url = await self.db.kv_get(KV_URL) or await asyncio.to_thread(self._find_or_make)
        if not self._url.endswith("/"):
            self._url += "/"
        await self.db.kv_set(KV_URL, self._url)
        return self._url

    def _find_or_make(self) -> str:
        import caldav

        with caldav.DAVClient(url=self.config.url, username=self.config.username, password=self.config.password, timeout=30) as client:
            principal = client.principal()
            for cal in principal.calendars():
                name = cal.get_display_name() if hasattr(cal, "get_display_name") else cal.name
                if name == self.name:
                    return str(cal.url)
            log.info("making calendar %r", self.name)
            return str(principal.make_calendar(name=self.name).url)

    def _client(self, base: str) -> httpx.AsyncClient:
        base_path = urlparse(base).path
        host = urlparse(base).hostname

        async def own_calendar_only(request: httpx.Request) -> None:
            path, file = request.url.path.rsplit("/", 1)[0] + "/", request.url.path.rsplit("/", 1)[-1]
            if (request.method not in ("PUT", "DELETE") or request.url.host != host or path != base_path
                    or not (file.startswith(PREFIX) and file.endswith(".ics"))):
                raise WriteRefused(f"only Audax's own events in its own calendar: refused {request.method} {request.url}")

        return httpx.AsyncClient(timeout=30, transport=self._transport, auth=(self.config.username, self.config.password),
                                 event_hooks={"request": [own_calendar_only]})

    async def add(self, summary: str, start: datetime | date, end: datetime | date | None = None,
                  location: str = "", note: str = "") -> str:
        """Puts one event in Audax's calendar; returns its uid. A date without a time is an all-day event."""
        uid = f"{PREFIX}{uuid.uuid4().hex[:16]}"
        ev = Event()
        ev.add("uid", uid)
        ev.add("summary", summary)
        ev.add("dtstamp", datetime.now(timezone.utc))
        if end is None:
            end = start + (timedelta(days=1) if not isinstance(start, datetime) else timedelta(hours=1))
        utc = lambda d: d.astimezone(timezone.utc) if isinstance(d, datetime) else d  # noqa: E731  (no VTIMEZONE needed)
        ev.add("dtstart", utc(start))
        ev.add("dtend", utc(end))
        if location:
            ev.add("location", location)
        if note:
            ev.add("description", note)
        cal = Calendar()
        cal.add("prodid", "-//Audax//kalender//SV")
        cal.add("version", "2.0")
        cal.add_component(ev)
        base = await self.url()
        async with self._client(base) as c:
            r = await c.put(urljoin(base, f"{uid}.ics"), content=cal.to_ical(),
                            headers={"Content-Type": "text/calendar; charset=utf-8", "If-None-Match": "*"})
            r.raise_for_status()
        return uid

    async def remove(self, uid: str) -> bool:
        if not uid.startswith(PREFIX):
            raise WriteRefused(f"not an event Audax made: {uid}")
        base = await self.url()
        async with self._client(base) as c:
            r = await c.delete(urljoin(base, f"{uid}.ics"))
        if r.status_code == 404:
            return False
        r.raise_for_status()
        return True


def build_writer(configs: list[CalendarConfig], settings: dict, db, tz: str) -> CalendarWriter | None:
    """From sources.yaml's calendars.write; None unless it names a configured caldav source."""
    w = settings.get("write") or {}
    source = next((c for c in configs if c.id == w.get("source") and c.type == "caldav" and c.configured), None)
    if not source or not w.get("name"):
        return None
    return CalendarWriter(source, str(w["name"]), db, tz)
