"""Training: what the tracker measured and what the owner says, made into five measures the chat plans from.

The Google Health app's own scores (readiness, cardio load) are not in its API, so the engine works out its own from
the same ingredients (docs/TRAINING.md):

1. Load: TRIMP (Banister), minutes weighted by how high the heart rate was between rest and max; this week against
   the four weeks before it.
2. Effort: how hard a session felt (1-10) times its minutes, for what the pulse misses, above all strength.
3. Recovery: HRV, resting heart rate and sleep against the owner's own last 28 measured nights, 1-100, 50 = as usual.
4. Sleep: last night and the week.
5. Direction: VO2 max and resting heart rate by month.

They are estimates and are always presented as such. When the owner tells what the app shows, those values are kept
beside ours and the scale is fitted to them. The measured values are fetched when asked for and never stored; only
what the owner tells is (`training_log`), with our own figure for a day the app's was given for.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from statistics import fmean, median, pstdev
from zoneinfo import ZoneInfo

from agent.health import HealthReader, KeyMissing, instant
from agent.mail import ScopeError

log = logging.getLogger(__name__)

SETTINGS = "training.settings"
SESSION = "session"                     # a log row the owner told; the other kinds are the app's values (APP)
BASELINE_DAYS, BASELINE_MIN = 28, 7     # nights a recovery is judged against, and the fewest that say anything
BASELINE_REACH = 60                     # how far back those nights are looked for: a tracker left off leaves gaps, and
                                        # the few alike nights after one make an ordinary change look like a big one
LOAD_DAYS = 35                          # this week and the four before it
WORN = 600                              # minutes of pulse that make a day count as measured
ACTIVE = 0.4                            # share of the heart rate reserve where load counts outside a recorded session
TRIMP = {"male": (0.64, 1.92), "female": (0.86, 1.67)}
FALLBACK_MAX = 190
HISTORY_DAYS, HISTORY_LINES = 90, 80
FIT_LOAD, FIT_RECOVERY = 3, 5           # how many of the app's values it takes before ours are fitted to them
APP = {"readiness": (1, 100), "cardio_load": (0, 2000)}


# --- the measures, as plain sums ----------------------------------------------------------------

def day_loads(pulse: list[tuple[datetime, float]], sessions: list[dict], rest: dict[date, float], top: float,
              sex: str, tz: ZoneInfo) -> tuple[dict[date, float], dict[date, int]]:
    """TRIMP per local day, and how many minutes of pulse each day had."""
    a, b = TRIMP.get(sex, TRIMP["male"])
    usual = median(rest.values())
    spans = [(s["start"], s["end"]) for s in sessions]
    load: dict[date, float] = defaultdict(float)
    minutes: dict[date, int] = defaultdict(int)
    for at, bpm in pulse:
        day = at.astimezone(tz).date()
        minutes[day] += 1
        low = rest.get(day, usual)
        x = min(max((bpm - low) / max(top - low, 1), 0), 1)
        if x >= ACTIVE or any(s <= at < e for s, e in spans):
            load[day] += x * a * math.exp(b * x)
    return dict(load), dict(minutes)


def week_against_month(by_day: dict[date, float], measured: set[date], today: date) -> dict | None:
    """The last seven days, today included, against a usual week in the four before them. None: too few measured days."""
    week = [today - timedelta(days=i) for i in range(7)]
    before = [d for d in (today - timedelta(days=i) for i in range(7, LOAD_DAYS)) if d in measured]
    if len(before) < 14:
        return None
    usual = 7 * fmean(by_day.get(d, 0) for d in before)
    now = sum(by_day.get(d, 0) for d in week)
    return {"week": now, "usual": usual, "ratio": now / usual if usual else None, "days": sum(d in measured for d in week)}


def recovery(day: date, hrv: dict[date, float], rest: dict[date, float], sleep: dict[date, float]) -> dict | None:
    """1-100 against the owner's own last 28 measured nights. None without that night's HRV or resting heart rate, or a baseline."""
    span = [day - timedelta(days=i) for i in range(1, BASELINE_REACH + 1)]   # newest first
    parts: dict[str, tuple[float, float]] = {}   # name -> (weight, how many deviations better than usual)

    def against(now: float, values: list[float], floor: float) -> float:
        return max(-2.5, min(2.5, (now - fmean(values)) / max(pstdev(values), floor)))

    logs = {d: math.log(v) for d, v in hrv.items() if v > 0}
    base = [logs[d] for d in span if d in logs][:BASELINE_DAYS]
    if day in logs and len(base) >= BASELINE_MIN:
        parts["HRV"] = (0.45, against(logs[day], base, 0.05))
    base = [rest[d] for d in span if d in rest][:BASELINE_DAYS]
    if day in rest and len(base) >= BASELINE_MIN:
        parts["resting heart rate"] = (0.25, -against(rest[day], base, 1.0))
    if not parts:
        return None
    base = [sleep[d] for d in span if d in sleep][:BASELINE_DAYS]
    if day in sleep and len(base) >= BASELINE_MIN:
        week = fmean(sleep[d] for d in (day - timedelta(days=i) for i in range(7)) if d in sleep)
        parts["sleep"] = (0.30, 0.6 * against(sleep[day], base, 30) + 0.4 * against(week, base, 30))
    z = sum(w * v for w, v in parts.values()) / sum(w for w, _ in parts.values())
    return {"score": max(1, min(100, round(50 + 20 * z))), "parts": {k: v for k, (_, v) in parts.items()}}


def level(score: float) -> str:
    return "high" if score >= 65 else "moderate" if score >= 30 else "low"   # the app's own bands


# --- the view -------------------------------------------------------------------------------------

class Training:
    def __init__(self, db, reader: HealthReader, tz: str = "Europe/Stockholm"):
        self.db, self.reader, self.tz = db, reader, ZoneInfo(tz)

    def today(self) -> date:
        return datetime.now(self.tz).date()

    # --- what the owner tells ---------------------------------------------------------------------

    async def log_session(self, day: date, activity: str, effort: float | None = None, minutes: int | None = None,
                          details: str = "", body: str = "", message_id: int | None = None) -> int:
        if effort is not None and not 1 <= effort <= 10:
            raise ValueError("effort is 1-10")
        if minutes is not None and not 1 <= minutes <= 1440:
            raise ValueError("minutes is 1-1440")
        if day > self.today():
            raise ValueError("a session is logged once it is done, not before")
        return await self.db.insert("training_log", kind=SESSION, day=str(day), activity=activity, effort=effort, minutes=minutes,
                                    details=details, body=body, message_id=message_id)

    async def app_value(self, day: date, measure: str, value: float, message_id: int | None = None) -> None:
        low, high = APP[measure]
        if not low <= value <= high:
            raise ValueError(f"{measure} is {low}-{high}")
        if day > self.today() or (measure == "cardio_load" and day == self.today()):
            raise ValueError("a day's cardio load is only comparable once the day is over: ask for yesterday's"
                             if measure == "cardio_load" else "that day hasn't been yet")
        await self.db.execute("DELETE FROM training_log WHERE kind = ? AND day = ?", (measure, str(day)))
        await self.db.insert("training_log", kind=measure, day=str(day), value=value, message_id=message_id)

    async def remove(self, entry_id: int) -> bool:
        return bool(await self.db.execute_count("DELETE FROM training_log WHERE id = ?", (entry_id,)))

    async def configure(self, max_hr: int | None = None, sex: str | None = None) -> dict:
        s = await self.db.kv_get(SETTINGS, {})
        if max_hr is not None:
            if not 120 <= max_hr <= 230:
                raise ValueError("max heart rate is 120-230")
            s["max_hr"] = max_hr
        if sex is not None:
            if sex not in TRIMP:
                raise ValueError("the formula has two versions: male or female")
            s["sex"] = sex
        await self.db.kv_set(SETTINGS, s)
        # our own figures were worked out with the old settings: worked out again at the next look
        await self.db.execute("UPDATE training_log SET ours = NULL WHERE kind = 'cardio_load'")
        return s

    async def place(self, name: str, equipment: str) -> bool:
        """What there is to train with at a place, the whole list each time. True if the place was known before."""
        name, equipment = name.strip(), equipment.strip()
        if not name or not equipment:
            raise ValueError("a place needs a name and its equipment")
        known = await self.db.fetchone("SELECT 1 FROM training_places WHERE name = ?", (name,))
        await self.db.execute("INSERT INTO training_places (name, equipment) VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET "
                              "equipment = excluded.equipment, updated_at = datetime('now')", (name, equipment))
        return known is not None

    async def places(self) -> str:
        rows = await self.db.fetchall("SELECT name, equipment, date(updated_at) AS day FROM training_places ORDER BY name")
        if not rows:
            return "Where they train: no place saved yet, so what there is to train with is unknown."
        return "\n".join(["Where they train, and what there is:", *(f"- {p['name']} (as of {p['day']}): {p['equipment']}" for p in rows)])

    async def remove_place(self, name: str) -> bool:
        return bool(await self.db.execute_count("DELETE FROM training_places WHERE name = ?", (name.strip(),)))

    # --- what was measured --------------------------------------------------------------------------

    async def _read(self, today: date) -> tuple[dict, list[str]]:
        """Everything the measures need. A kind that couldn't be read is named, never taken for a zero."""
        await self.reader.ready()   # once, before they all ask; a wrong key or token is raised here
        end = today + timedelta(days=1)
        month, half_year = today - timedelta(days=70), today - timedelta(days=180)
        start = datetime.combine(today - timedelta(days=LOAD_DAYS - 1), time(), self.tz)
        asks = {
            "hrv": self.reader.points("daily-heart-rate-variability", month, end),
            "rest": self.reader.points("daily-resting-heart-rate", half_year, end),
            "vo2": self.reader.points("daily-vo2-max", half_year, end),
            "breath": self.reader.points("daily-respiratory-rate", month, end),
            "skin": self.reader.points("daily-sleep-temperature-derivations", month, end),
            "zones": self.reader.points("daily-heart-rate-zones", today - timedelta(days=7), end),
            "sleep": self.reader.points("sleep", month, end),
            "sessions": self.reader.points("exercise", today - timedelta(days=LOAD_DAYS - 1), end),
            "pulse": self.reader.pulse(start, datetime.now(self.tz)),
        }
        got = dict(zip(asks, await asyncio.gather(*asks.values(), return_exceptions=True)))
        missing = []
        for k, v in got.items():
            if isinstance(v, (KeyMissing, ScopeError)):
                raise v
            if isinstance(v, BaseException):
                log.warning("health: %s failed: %s", k, type(v).__name__)
                missing.append(k)
                got[k] = []
        return got, missing

    async def overview(self) -> str:
        today = self.today()
        raw, missing = await self._read(today)
        settings = await self.db.kv_get(SETTINGS, {})
        hrv = _daily(raw["hrv"], "averageHeartRateVariabilityMilliseconds")
        rest = _daily(raw["rest"], "beatsPerMinute")
        vo2 = _daily(raw["vo2"], "vo2Max")
        sleep = _nights(raw["sleep"])
        sessions = [s for s in map(self._session, raw["sessions"]) if s]
        rows = [dict(r) for r in await self.db.fetchall("SELECT * FROM training_log ORDER BY day DESC, id DESC LIMIT 400")]
        told = [r for r in rows if r["kind"] == SESSION]
        self._pair(told, sessions)

        out = [f"Training overview, today is {_day(today)}. Measured by the owner's tracker (Google Health) and told by the owner. Recovery and load "
               "are Audax's own estimates, not the app's scores; say so if you give the figure."]
        if missing:
            out.append(f"Could NOT be read right now: {', '.join(missing)}. What rests on them is missing below, not zero.")

        # recovery
        rec = recovery(today, hrv, rest, sleep)
        offset = await self._fit_recovery(rows, hrv, rest, sleep)
        app_today = next((r["value"] for r in rows if r["kind"] == "readiness" and r["day"] == str(today)), None)
        if rec:
            score = max(1, min(100, round(rec["score"] + (offset or 0))))
            why = ", ".join(f"{k} {_words(v)}" for k, v in rec["parts"].items())
            # until it is fitted, a figure of ours beside the app's reads as a wrong copy of it: the word is what holds
            out.append(f"\nRecovery today: {level(score)}; {why}. " + (f"About {score}/100 on the app's scale." if offset is not None else
                       f"(Ours is {score}/100, not yet fitted to the app's: give the word, not the figure.)"))
        else:
            out.append("\nRecovery today: can't be told (last night isn't synced yet, or fewer than 7 earlier nights).")
        if app_today is not None:
            out.append(f"The app's own readiness today, told by the owner: {app_today:g} ({level(app_today)}). This is the one to use and to name, not ours.")

        # sleep
        if sleep:
            recent = [sleep[d] for d in (today - timedelta(days=i) for i in range(7)) if d in sleep]
            earlier = [v for d, v in sleep.items() if today - timedelta(days=35) <= d < today - timedelta(days=6)]
            out.append(f"Sleep: last night {_hours(sleep[today]) if today in sleep else 'not synced'}; "
                       + (f"last 7 days {_hours(fmean(recent))} a night ({len(recent)} nights)" if recent else "no nights the last 7 days")
                       + (f"; the four weeks before {_hours(fmean(earlier))}" if earlier else "") + ".")

        # load
        top, assumed = self._max_hr(settings, raw["zones"], raw["pulse"])
        if raw["pulse"] and rest:
            loads, minutes = day_loads(raw["pulse"], sessions, rest, top, settings.get("sex", "male"), self.tz)
            measured = {d for d, n in minutes.items() if n >= WORN}
            scale = await self._fit_load(rows, loads, measured)
            w = week_against_month(loads, measured | {today}, today)
            days = [today - timedelta(days=i) for i in range(6, -1, -1)]
            line = ", ".join(f"{d:%a} " + (f"{loads.get(d, 0) * (scale or 1):.0f}" if d in measured or loads.get(d) else "not worn")
                             for d in days)
            if w:
                out.append(f"\nLoad, last 7 days: {w['week'] * (scale or 1):.0f}, a usual week {w['usual'] * (scale or 1):.0f}"
                           + (f" ({w['ratio']:.0%} of usual: {_load_words(w['ratio'])})" if w["ratio"] else "")
                           + f"; {w['days']} of 7 days measured. By day: {line}.")
            else:
                out.append(f"\nLoad by day: {line}. Too few measured days in the four weeks before to say what is usual.")
            if assumed:
                out.append(f"Max heart rate is assumed to be {top:.0f} ({assumed}); if the owner knows theirs, save it with action=settings.")
            if "sex" not in settings:
                out.append("The load formula has a version for men and one for women; the men's is used until the owner says (action=settings).")
        else:
            out.append("\nLoad: can't be worked out (no pulse or resting heart rate).")

        # effort
        efforts: dict[date, float] = defaultdict(float)
        for r in told:
            if r["effort"] and r["minutes"]:
                efforts[date.fromisoformat(r["day"])] += r["effort"] * r["minutes"]
        first = min(efforts, default=today)
        week = sum(v for d, v in efforts.items() if today - timedelta(days=6) <= d <= today)
        if first <= today - timedelta(days=LOAD_DAYS - 7):
            usual = sum(v for d, v in efforts.items() if today - timedelta(days=LOAD_DAYS) < d <= today - timedelta(days=7)) / 4
            out.append(f"Effort (how hard it felt × minutes), last 7 days: {week:.0f}, a usual week {usual:.0f}.")
        elif efforts:
            out.append(f"Effort (how hard it felt × minutes), last 7 days: {week:.0f}; logged since {first}, too short to say what is usual.")

        # sessions
        out.append("\nTheir sessions the last 14 days, from the tracker. These are the training you know of: never say you see none. "
                   "It has no exercises or weights, and pulse says little about how heavy strength work was; a 'Workout' may be strength: ask what they did.")
        out += [_session_line(s) for s in sessions if s["day"] > today - timedelta(days=14)] or ["- none"]
        out.append("What the owner has told about sessions (exercises, weights, how it felt), newest first:")
        out += [_told_line(r) for r in told[:14]] or ["- nothing yet"]

        out.append("\n" + await self.places())

        # direction and signs
        if trend := [f"{name}: {_months(v)}" for name, v in (("VO2 max", vo2), ("resting heart rate", rest)) if v]:
            out.append("\nBy month (median): " + "; ".join(trend) + ".")
        signs = _signs(today, _daily(raw["breath"], "breathsPerMinute"), _daily(raw["skin"], "nightlyTemperatureCelsius"))
        if signs:
            out.append(f"Out of the ordinary last night: {', '.join(signs)}. It can mean many things or nothing: ask how they feel, never diagnose.")
        out.append(await self._fitting(rows))
        return "\n".join(x for x in out if x)

    # --- looking back ----------------------------------------------------------------------------------

    async def _between(self, start: date, end: date) -> tuple[list[dict], list[dict]]:
        """The tracker's sessions and the owner's log, both ends included, newest first."""
        await self.reader.ready()
        sessions = [s for s in map(self._session, await self.reader.points("exercise", start, end + timedelta(days=1))) if s]
        sessions.sort(key=lambda s: s["start"], reverse=True)
        told = [dict(r) for r in await self.db.fetchall(
            "SELECT * FROM training_log WHERE kind = ? AND day BETWEEN ? AND ? ORDER BY day DESC, id DESC", (SESSION, str(start), str(end)))]
        self._pair(told, sessions)
        return sessions, told

    async def history(self, start: date | None = None, end: date | None = None, find: str = "") -> str:
        """What they trained in a period (90 days when not said), by month and session by session. `find` keeps the days
        where the tracker's name or the owner's own words hold it, so an exercise can be followed over time."""
        end = min(end or self.today(), self.today())
        start = start or end - timedelta(days=HISTORY_DAYS)
        if start > end:
            raise ValueError("the period starts after it ends")
        sessions, told = await self._between(start, end)
        names = sorted({s["name"] for s in sessions} | {r["activity"] for r in told})
        if word := find.strip().lower():
            days = ({str(s["day"]) for s in sessions if word in s["name"].lower()}
                    | {r["day"] for r in told if word in f"{r['activity']} {r['details']}".lower()})
            sessions, told = [s for s in sessions if str(s["day"]) in days], [r for r in told if r["day"] in days]
        out = [f"Training {start} to {end}" + (f", days with '{find}'" if word else "") + ". [t] the tracker recorded it, [number] the owner "
               "logged it; the same day in both is usually the same session."]
        if not sessions and not told:
            return out[0] + "\nNothing found." + (f" What there is in the period: {', '.join(names)}." if names else "")
        months: dict[str, list[dict]] = defaultdict(list)
        for s in sessions:
            months[f"{s['day']:%Y-%m}"].append(s)
        out += [f"{m}: {len(v)} recorded, {sum(s['minutes'] for s in v)} min" for m, v in sorted(months.items(), reverse=True)]
        lines = [(str(s["day"]), 0, "- [t]" + _session_line(s)[1:]) for s in sessions] + [(r["day"], 1, _told_line(r)) for r in told]
        lines.sort(key=lambda x: (x[0], x[1]), reverse=True)
        out += [x[2] for x in lines[:HISTORY_LINES]]
        if len(lines) > HISTORY_LINES:
            out.append(f"({len(lines) - HISTORY_LINES} older lines not shown: ask for a shorter period or an earlier end)")
        return "\n".join(out)

    async def session(self, day: date) -> str:
        """How the sessions of one day went, beside the last few of the same kind."""
        sessions, told = await self._between(day - timedelta(days=HISTORY_DAYS), day)
        mine = [s for s in sessions if s["day"] == day]
        logged = [r for r in told if r["day"] == str(day)]
        if not mine and not logged:
            return f"Nothing recorded or logged on {day}."
        out = [f"Sessions on {_day(day)}, as Google Health recorded them and the owner told:"]
        for s in mine:
            out.append(_session_line(s))
            more = [f"{s['kcal']:.0f} kcal" if s["kcal"] else "", f"{s['zone_minutes']} active zone minutes" if s["zone_minutes"] else "",
                    "minutes by pulse zone: " + ", ".join(f"{k} {v:.0f}" for k, v in s["zones"].items()) if s["zones"] else "",
                    "splits: " + "; ".join(s["splits"][:20]) if s["splits"] else "", f"note: {s['notes']}" if s["notes"] else ""]
            try:
                pulse = [b for _, b in await self.reader.pulse(s["start"], s["end"])]
            except Exception as e:
                log.warning("health: pulse of a session failed: %s", type(e).__name__)
                more.append("its pulse couldn't be read right now")
            else:
                if len(pulse) >= 5:
                    parts = [pulse[i * len(pulse) // 5:(i + 1) * len(pulse) // 5] for i in range(5)]
                    more.append(f"highest minute {max(pulse):.0f}, average by fifth of the session " + ", ".join(f"{fmean(p):.0f}" for p in parts))
            out += [f"  {x}" for x in more if x]
            if before := [x for x in sessions if x["name"] == s["name"] and x["start"] < s["start"]][:5]:
                out.append(f"  Earlier {s['name']}:")
                out += ["  " + _session_line(x) for x in before]
        out += ["The owner's words:"] + ([_told_line(r) for r in logged] or ["- nothing logged: ask how it felt if it matters"])
        return "\n".join(out)

    def _session(self, e: dict) -> dict | None:
        try:
            start, end = instant(e["interval"]["startTime"]), instant(e["interval"]["endTime"])
        except (KeyError, ValueError):
            return None
        m = e.get("metricsSummary") or {}
        active = e.get("activeDuration", "")
        minutes = float(active[:-1]) / 60 if active.endswith("s") else (end - start).total_seconds() / 60
        return {"start": start, "end": end, "day": start.astimezone(self.tz).date(), "at": f"{start.astimezone(self.tz):%H:%M}",
                "name": e.get("displayName") or e.get("exerciseType", "?"), "minutes": round(minutes),
                "pulse": m.get("averageHeartRateBeatsPerMinute"), "km": float(m.get("distanceMillimeters") or 0) / 1e6,
                "kcal": m.get("caloriesKcal"), "zone_minutes": m.get("activeZoneMinutes"), "notes": e.get("notes") or "",
                "zones": {k: float(v.rstrip("s")) / 60 for k in ("light", "moderate", "vigorous", "peak")
                          if (v := (m.get("heartRateZoneDurations") or {}).get(f"{k}Time"))},
                "splits": [x for x in (_split(p) for p in e.get("splits") or e.get("splitSummaries") or []) if x]}

    @staticmethod
    def _pair(told: list[dict], sessions: list[dict]) -> None:
        """A logged session without minutes takes them from the tracker, when the day has just one of each."""
        for r in told:
            same = [s for s in sessions if str(s["day"]) == r["day"]]
            if r["minutes"] is None and len(same) == 1 and sum(x["day"] == r["day"] for x in told) == 1:
                r["minutes"] = same[0]["minutes"]

    @staticmethod
    def _max_hr(settings: dict, zones: list[dict], pulse: list[tuple[datetime, float]]) -> tuple[float, str]:
        if settings.get("max_hr"):
            return settings["max_hr"], ""
        seen = max((b for _, b in pulse), default=0)
        tops = [float(z["maxBeatsPerMinute"]) for d in zones for z in d.get("heartRateZones", [])
                if z.get("heartRateZoneType") == "PEAK" and z.get("maxBeatsPerMinute")]
        if tops and 150 <= tops[-1] < 220:   # 220 and above is the scale's end, not a person's max
            return max(tops[-1], seen), "the top of the tracker's peak zone"
        return max(FALLBACK_MAX, seen), "a general figure"

    # --- fitted to the app's own values ---------------------------------------------------------------

    async def _fit_load(self, rows: list[dict], loads: dict[date, float], measured: set[date]) -> float | None:
        for r in rows:
            d = date.fromisoformat(r["day"])
            if r["kind"] == "cardio_load" and r["ours"] is None and d in measured and d < self.today():
                r["ours"] = loads.get(d, 0.0)
                await self.db.execute("UPDATE training_log SET ours = ? WHERE id = ?", (r["ours"], r["id"]))
        ratios = [r["value"] / r["ours"] for r in rows if r["kind"] == "cardio_load" and r["ours"] and r["value"]][:14]
        return median(ratios) if len(ratios) >= FIT_LOAD else None

    async def _fit_recovery(self, rows: list[dict], hrv: dict, rest: dict, sleep: dict) -> float | None:
        for r in rows:
            if r["kind"] == "readiness" and r["ours"] is None and (rec := recovery(date.fromisoformat(r["day"]), hrv, rest, sleep)):
                r["ours"] = rec["score"]
                await self.db.execute("UPDATE training_log SET ours = ? WHERE id = ?", (r["ours"], r["id"]))
        off = [r["value"] - r["ours"] for r in rows if r["kind"] == "readiness" and r["ours"] is not None][:14]
        return median(off) if len(off) >= FIT_RECOVERY else None

    @staticmethod
    async def _fitting(rows: list[dict]) -> str:
        n = {k: sum(r["kind"] == k and r["ours"] is not None for r in rows) for k in APP}
        parts = [f"{k} {'fitted to' if n[k] >= need else 'not fitted yet,'} {n[k]} of the app's values" + ("" if n[k] >= need else f" (needs {need})")
                 for k, need in (("readiness", FIT_RECOVERY), ("cardio_load", FIT_LOAD))]
        return "\nOur scale against the app's: " + "; ".join(parts) + "."


# --- small helpers ----------------------------------------------------------------------------------

def _daily(points: list[dict], field: str) -> dict[date, float]:
    out = {}
    for p in points:
        d = p.get("date") or {}
        if p.get(field) is not None and d.get("year") and d.get("month") and d.get("day"):
            out[date(d["year"], d["month"], d["day"])] = float(p[field])
    return out


def _nights(points: list[dict]) -> dict[date, float]:
    """Minutes asleep by the local day they ended on, naps included."""
    out: dict[date, float] = defaultdict(float)
    for s in points:
        asleep = (s.get("summary") or {}).get("minutesAsleep")
        i = s.get("interval") or {}
        if asleep is None or "endTime" not in i:
            continue
        shift = timedelta(seconds=float((i.get("endUtcOffset") or "0s").rstrip("s")))
        out[(instant(i["endTime"]) + shift).date()] += float(asleep)
    return dict(out)


def _signs(today: date, breath: dict[date, float], skin: dict[date, float]) -> list[str]:
    out = []
    for name, values, floor in (("breathing rate", breath, 0.5), ("skin temperature", skin, 0.3)):
        base = [v for d, v in values.items() if today - timedelta(days=BASELINE_DAYS) <= d < today]
        if today in values and len(base) >= BASELINE_MIN and (values[today] - fmean(base)) / max(pstdev(base), floor) >= 2:
            out.append(f"{name} {values[today]:.1f} against a usual {fmean(base):.1f}")
    return out


def _day(d: date) -> str:
    """With its weekday: left to work it out from the date, the model gets it wrong."""
    return f"{d:%a} {d}"


def _hours(minutes: float) -> str:
    return f"{int(round(minutes)) // 60} h {int(round(minutes)) % 60:02d} min"


def _words(z: float) -> str:
    return ("much better than usual" if z >= 1.5 else "better than usual" if z >= 0.5 else "as usual" if z > -0.5
            else "worse than usual" if z > -1.5 else "much worse than usual")


def _load_words(ratio: float) -> str:
    return ("clearly less" if ratio < 0.8 else "about the usual" if ratio <= 1.3 else "clearly more, a reason to hold back"
            ) + "; a rule of thumb, not a limit"


def _months(values: dict[date, float]) -> str:
    by: dict[str, list[float]] = defaultdict(list)
    for d, v in values.items():
        by[f"{d:%Y-%m}"].append(v)
    return ", ".join(f"{m} {median(v):.0f}" for m, v in sorted(by.items()))


def _split(p: dict) -> str:
    m = p.get("metricsSummary") or {}
    km, active = float(m.get("distanceMillimeters") or 0) / 1e6, (p.get("activeDuration") or "").rstrip("s")
    parts = [f"{km:.2f} km" if km else "", f"{int(float(active)) // 60}:{int(float(active)) % 60:02d}" if active else "",
             f"pulse {m['averageHeartRateBeatsPerMinute']}" if m.get("averageHeartRateBeatsPerMinute") else ""]
    return " ".join(x for x in parts if x)


def _session_line(s: dict) -> str:
    return (f"- {_day(s['day'])} {s['at']} {s['name']}, {s['minutes']} min" + (f", average pulse {s['pulse']}" if s["pulse"] else "")
            + (f", {s['km']:.1f} km" if s["km"] >= 0.1 else ""))


def _told_line(r: dict) -> str:
    return (f"- [{r['id']}] {_day(date.fromisoformat(r['day']))} {r['activity']}" + (f", {r['minutes']} min" if r["minutes"] else "")
            + (f", effort {r['effort']:g}/10" if r["effort"] else "") + (f": {r['details']}" if r["details"] else "")
            + (f" · body: {r['body']}" if r["body"] else ""))
