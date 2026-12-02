from tests.conftest import known_owner
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from agent.claude_gate import ClaudeGate, RunResult
from agent.config import load_settings
from agent.db import Database
from agent.pipeline.dispatcher import FOCUS_KEY, Dispatcher
from agent.pipeline.outbox import Outbox, add_candidate
from agent.pipeline.triage import Triage
from agent.schedule import utc_iso
from agent.research import ResearchTask, Researcher, normalize_url
from agent.schedule import Schedule, utc_iso
from agent.telegram_bot import _parse_duration

TZ = ZoneInfo("Europe/Stockholm")
NOW = datetime(2026, 10, 12, 14, 0, tzinfo=TZ)


class FakeMemory:
    path = __import__("pathlib").Path("/nonexistent-memory")

    def read(self, *names):
        return "(minne)"

    def section(self, name, heading):
        return "(minne)"


class Clock(Schedule):
    at = None  # a test can move the clock

    def now(self):
        return Clock.at or NOW

    async def slots(self, start, end, include_not_mine=False):
        return []


@pytest.fixture
async def db(tmp_path):
    d = Database(tmp_path / "t.db")
    await d.open()
    yield d
    await d.close()


def gate_returning(db, tmp_path, structured, calls=None):
    async def runner(task, ws, on_rl):
        if calls is not None:
            calls.append(task)
        return RunResult(text="", structured=structured(task) if callable(structured) else structured)

    return ClaudeGate(db, tmp_path, runner=runner)


async def make_dispatcher(db, tmp_path, structured, calls=None, owner_known=True):
    if owner_known:   # the desk works for someone Audax knows; a new owner's delivery waits (see the test below)
        await known_owner(db)
    sent = []

    async def send_text(text, candidate_id=None, origin=None):
        sent.append(text)
        return [await db.execute("INSERT INTO messages (telegram_message_id, direction, text) VALUES (1, 'out', ?)", (text,))]

    async def send_poll(q, opts):
        return "p", None

    schedule = Clock(load_settings(), db, [])
    outbox = Outbox(db, schedule, send_text)
    d = Dispatcher(load_settings(), db, gate_returning(db, tmp_path, structured, calls), FakeMemory(), schedule, outbox, send_poll)
    return d, sent


# --- dispatcher -------------------------------------------------------------


async def test_dispatcher_sends_now_plans_later_shelves_and_drops(db, tmp_path):
    a = await add_candidate(db, "event", "Hackathon", "Hackathon på Uni", {}, url="https://x/a")
    b = await add_candidate(db, "opportunity", "Jobb", "Sommarjobb", {}, url="https://x/b")
    p = await add_candidate(db, "opportunity", "Praktik", "Praktik hos X", {}, url="https://x/p")
    c = await add_candidate(db, "news", "Nyhet", "Kul nyhet", {})
    e = await add_candidate(db, "event", "Gammalt", "Redan över", {})
    decisions = {
        "decisions": [
            {"candidate_id": a, "decision": "now", "reason": "lucka nu"},
            {"candidate_id": b, "decision": "now", "reason": "lucka nu"},
            {"candidate_id": p, "decision": "at", "at": "2026-10-13 12:10", "reason": "lunchen i morgon"},
            {"candidate_id": c, "decision": "shelf", "reason": "inte värt att störa"},
            {"candidate_id": e, "decision": "drop", "reason": "utgånget"},
        ],
    }
    d, sent = await make_dispatcher(db, tmp_path, decisions)
    await d.run()

    assert len(sent) == 1 and "https://x/a" in sent[0] and "https://x/b" in sent[0]  # one message, both items
    status = {r["id"]: r["status"] for r in await db.fetchall("SELECT id, status FROM candidates")}
    assert status == {a: "sent", b: "sent", p: "scheduled", c: "shelved", e: "dropped"}
    assert "#F" in await d.agenda.upcoming() and "Praktik" in await d.agenda.upcoming()
    assert (await db.fetchone("SELECT count(*) AS n FROM decisions"))["n"] == 5

    Clock.at = NOW.replace(day=13, hour=12, minute=10)  # the planned moment: Python delivers, no Claude run
    try:
        await d.tick()
    finally:
        Clock.at = None
    assert len(sent) == 2 and "https://x/p" in sent[1]


async def test_dispatcher_only_thinks_about_new_findings(db, tmp_path):
    calls = []
    a = await add_candidate(db, "event", "A", "A", {})
    d, _ = await make_dispatcher(
        db, tmp_path, lambda t: {"decisions": [{"candidate_id": cid, "decision": "at", "at": "2026-10-13 09:00", "reason": "i morgon"}
                                               for cid in (a, a + 1)]}, calls)
    await d.run()
    await d.run()
    await d.tick()
    assert len(calls) == 1  # decided once; waiting costs nothing
    await add_candidate(db, "event", "B", "B", {})
    await d.run()
    assert len(calls) == 2


async def test_the_owners_focus_and_quiet_hours_always_hold(db, tmp_path):
    a = await add_candidate(db, "event", "A", "inte akut", {})
    b = await add_candidate(db, "schedule_change", "B", "akut", {}, latest_useful=utc_iso(NOW + timedelta(minutes=30)))
    d, sent = await make_dispatcher(
        db, tmp_path,
        {"decisions": [{"candidate_id": a, "decision": "now", "reason": "x"}, {"candidate_id": b, "decision": "now", "reason": "y"}]},
    )
    await d.silence(FOCUS_KEY, NOW + timedelta(hours=1))   # only what matters: what can't wait past its moment goes
    await d.run()
    assert sent == ["akut"]
    held = await db.fetchone("SELECT status, deliver_at FROM candidates WHERE id = ?", (a,))
    assert held["status"] == "scheduled" and held["deliver_at"].startswith("2026-10-12T13:00")  # when focus ends (15:00 local)

    c = await add_candidate(db, "event", "C", "sent kväll", {}, latest_useful=utc_iso(NOW.replace(hour=23, minute=45)))
    d2, sent2 = await make_dispatcher(db, tmp_path, {"decisions": [{"candidate_id": c, "decision": "now", "reason": "z"}]})
    Clock.at = NOW.replace(hour=23, minute=30)
    try:
        await d2.run()
    finally:
        Clock.at = None
    assert sent2 == []  # quiet hours hold even what was decided "now"
    assert (await db.fetchone("SELECT deliver_at FROM candidates WHERE id = ?", (c,)))["deliver_at"].startswith("2026-10-13T04:30")


async def test_a_booking_is_checked_before_it_is_promised_and_delivered_through_the_voice(db, tmp_path):
    d, sent = await make_dispatcher(db, tmp_path, {"decisions": []})
    late = NOW.replace(hour=23, minute=30)
    bid, conflicts = await d.agenda.book("reminder", "Google", "Sök Google-praktiken", late, "assistant", fixed=True)
    assert bid is None and "nattro" in conflicts[0]  # nothing promised yet
    bid, _ = await d.agenda.book("reminder", "Google", "Sök Google-praktiken", NOW.replace(hour=16), "assistant", fixed=True, ref="#S1")
    assert "fast" in await d.agenda.upcoming()
    assert "ägarens egen bokning" in await d.agenda.move(f"#B{bid}", NOW.replace(hour=18), "manager")  # Manager can't move it
    spoken = []

    async def speak(instruction, about=frozenset()):
        spoken.append(instruction)
        return [await db.execute("INSERT INTO messages (telegram_message_id, direction, text) VALUES (3, 'out', 'påminnelse')")]

    d.outbox.speak = speak
    Clock.at = NOW.replace(hour=16, minute=1)
    try:
        await d.tick()
        await d.tick()
    finally:
        Clock.at = None
    assert len(spoken) == 1 and f"#B{bid}" in spoken[0] and "Sök Google-praktiken" in spoken[0]
    assert (await db.fetchone("SELECT status FROM bookings WHERE id = ?", (bid,)))["status"] == "sent"
    refs = {r["ref"] for r in await db.fetchall("SELECT ref FROM message_refs")}
    assert refs == {f"#B{bid}", "#S1"}


async def test_dispatcher_falls_back_when_claude_fails(db, tmp_path):
    await add_candidate(db, "event", "A", "inte akut", {}, latest_useful=utc_iso(NOW + timedelta(days=5)))
    await add_candidate(db, "schedule_change", "B", "akut", {}, latest_useful=utc_iso(NOW + timedelta(hours=2)))
    d, sent = await make_dispatcher(db, tmp_path, None)  # structured=None -> treated as failure
    await d.run()
    assert sent == ["akut"]
    assert (await db.fetchone("SELECT module FROM decisions"))["module"] == "fallback@1"


# --- triage -----------------------------------------------------------------


async def test_triage_creates_candidates_and_drops(db, tmp_path):
    e1 = await db.execute("INSERT INTO events (source, kind, dedupe_key, payload) VALUES ('research:x', 'event', 'a', ?)",
                          (json.dumps({"title": "Bra", "url": "https://a", "date": "2030-10-20"}),))
    e2 = await db.execute("INSERT INTO events (source, kind, dedupe_key, payload) VALUES ('research:x', 'event', 'b', ?)",
                          (json.dumps({"title": "Dåligt", "url": "https://b"}),))
    lv = dict(relevance="high", actionability="high", novelty="high", confidence="high", complement="high")
    out = {"items": [
        {"event_id": e1, "keep": True, "brief": "Kolla in det här", "reason": "passar", **lv},
        {"event_id": e2, "keep": False, "brief": "-", "reason": "irrelevant", **lv},
    ]}
    t = Triage(load_settings(), db, gate_returning(db, tmp_path, out), FakeMemory())
    assert await t.run() == 1
    rows = {r["title"]: r for r in await db.fetchall("SELECT * FROM candidates")}
    assert rows["Bra"]["status"] == "pending" and rows["Bra"]["expires_at"].startswith("2030-10-20T21:59")
    assert rows["Dåligt"]["status"] == "dropped"
    assert json.loads(rows["Bra"]["features"])["relevance"] == "high"
    assert await t.run() == 0  # events are marked triaged


# --- research ---------------------------------------------------------------


async def test_research_stores_new_findings_and_dedupes(db, tmp_path):
    finding = {"title": "Hack", "url": "https://Event.se/hack/?utm_source=x", "summary": "s", "why_you": "w", "kind": "event"}
    r = Researcher(load_settings(), db, gate_returning(db, tmp_path, {"findings": [finding]}), FakeMemory())
    task = ResearchTask("events", "mål", "Sthlm", 4, True)
    assert await r.run(task) == 1
    assert await r.run(task) == 0  # same URL again
    assert normalize_url("https://Event.se/hack/?utm_source=x") == "https://event.se/hack"


def test_parse_duration():
    assert _parse_duration("2h") == timedelta(hours=2)
    assert _parse_duration("30m") == timedelta(minutes=30)
    assert _parse_duration("1h30m") == timedelta(hours=1, minutes=30)
    assert _parse_duration("imorgon") is None


async def test_delivery_goes_through_the_voice_and_never_sends_the_draft(db, tmp_path):
    a = await add_candidate(db, "event", "Hackathon", "Hackathon på Uni", {}, url="https://h")
    d, sent = await make_dispatcher(db, tmp_path, {"decisions": [{"candidate_id": a, "decision": "now", "reason": "lucka"}]})
    spoken = []

    async def speak(instruction, about=frozenset()):
        spoken.append(instruction)
        return [await db.execute("INSERT INTO messages (telegram_message_id, direction, text, origin, in_session) VALUES (2, 'out', 'Kolla Uni-hacket', 'proactive', 1)")]

    d.outbox.speak = speak
    await d.run()
    assert sent == [] and "Hackathon på Uni" in spoken[0] and "https://h" in spoken[0]
    assert (await db.fetchone("SELECT candidate_id FROM message_candidates"))["candidate_id"] == a

    b = await add_candidate(db, "event", "B", "Utkast B", {})
    d2, sent2 = await make_dispatcher(db, tmp_path, {"decisions": [{"candidate_id": b, "decision": "now", "reason": "x"}]})

    async def broken(instruction):
        raise RuntimeError("quota")

    d2.outbox.speak = broken
    await d2.run()
    assert sent2 == []  # the draft is for the office, never sent as it is (the leaks of 19 Oct)
    assert (await db.fetchone("SELECT status FROM candidates WHERE id = ?", (b,)))["status"] == "pending"  # waits for the next round


# --- robustness: at most once, whatever runs concurrently (duplicates on 12 Oct) -------------------------


async def test_concurrent_dispatcher_runs_deliver_a_candidate_once(db, tmp_path):
    import asyncio

    a = await add_candidate(db, "news", "Nordljus 2", "Trailer ute", {}, url="https://m")
    d, sent = await make_dispatcher(db, tmp_path, {"decisions": [{"candidate_id": a, "decision": "now", "reason": "nu"}]})
    await asyncio.gather(d.run(force=True), d.run(force=True), d.run(force=True))
    assert len(sent) == 1
    assert (await db.fetchone("SELECT status FROM candidates WHERE id = ?", (a,)))["status"] == "sent"


async def test_delivering_the_same_row_twice_sends_once(db, tmp_path):
    a = await add_candidate(db, "news", "X", "Y", {})
    d, sent = await make_dispatcher(db, tmp_path, {"decisions": []})
    row = await db.fetchone("SELECT * FROM candidates WHERE id = ?", (a,))
    await d.outbox.deliver([row])
    await d.outbox.deliver([row])  # a stale copy from a second, overlapping run
    assert len(sent) == 1


async def test_chat_can_decline_a_delivery_it_already_made(db, tmp_path):
    from agent.pipeline.outbox import AlreadySaid

    a = await add_candidate(db, "news", "X", "Y", {})
    d, sent = await make_dispatcher(db, tmp_path, {"decisions": []})

    async def speak(instruction, about=frozenset()):
        assert f"#F{a}" in instruction and about == {f"#F{a}"}
        raise AlreadySaid()

    d.outbox.speak = speak
    await d.outbox.deliver([await db.fetchone("SELECT * FROM candidates WHERE id = ?", (a,))])
    assert sent == []  # no fallback draft either
    assert (await db.fetchone("SELECT status FROM candidates WHERE id = ?", (a,)))["status"] == "dropped"


async def test_breaker_holds_delivery_when_something_loops(db, tmp_path):
    from agent.pipeline.outbox import BREAKER_PER_HOUR

    for _ in range(BREAKER_PER_HOUR):
        await db.execute("INSERT INTO messages (telegram_message_id, direction, text, origin) VALUES (1, 'out', 'x', 'proactive')")
    a = await add_candidate(db, "news", "X", "Y", {})
    d, sent = await make_dispatcher(db, tmp_path, {"decisions": []})
    await d.outbox.deliver([await db.fetchone("SELECT * FROM candidates WHERE id = ?", (a,))])
    assert sent == [] and (await db.fetchone("SELECT status FROM candidates WHERE id = ?", (a,)))["status"] == "pending"
    assert await db.kv_get("outbox.breaker")


async def test_failed_delivery_releases_and_crash_recovery(db, tmp_path):
    a = await add_candidate(db, "news", "X", "Y", {})
    d, _ = await make_dispatcher(db, tmp_path, {"decisions": []})

    async def down(text, candidate_id=None, origin=None):
        raise RuntimeError("telegram down")

    d.outbox.send_text = down
    await d.outbox.deliver([await db.fetchone("SELECT * FROM candidates WHERE id = ?", (a,))])
    assert (await db.fetchone("SELECT status FROM candidates WHERE id = ?", (a,)))["status"] == "pending"

    b = await add_candidate(db, "news", "B", "B", {})
    await db.execute("UPDATE candidates SET status = 'sending' WHERE id IN (?, ?)", (a, b))
    mid = await db.execute("INSERT INTO messages (telegram_message_id, direction, text) VALUES (1, 'out', 'b')")
    await db.execute("INSERT INTO message_candidates (message_id, candidate_id) VALUES (?, ?)", (mid, b))
    await d.outbox.recover()
    status = {r["id"]: r["status"] for r in await db.fetchall("SELECT id, status FROM candidates")}
    assert status == {a: "pending", b: "sent"}


async def test_concurrent_triage_makes_one_candidate_per_event(db, tmp_path):
    import asyncio

    e = await db.execute("INSERT INTO events (source, kind, dedupe_key, payload) VALUES ('stream:x', 'news', 'k', ?)",
                         (json.dumps({"title": "Inkubatorn", "url": "https://i"}),))
    lv = dict(relevance="high", actionability="high", novelty="high", confidence="high", complement="high")
    t = Triage(load_settings(), db, gate_returning(db, tmp_path, {"items": [{"event_id": e, "keep": True, "brief": "b", "reason": "r", **lv}]}), FakeMemory())
    await asyncio.gather(t.run(), t.run())
    assert (await db.fetchone("SELECT count(*) AS n FROM candidates WHERE event_id = ?", (e,)))["n"] == 1


async def test_triage_sees_what_was_already_sent(db, tmp_path):
    calls = []
    sent = await add_candidate(db, "news", "Nordljus 2 trailer", "b", {}, url="https://yt/x")
    await db.execute("UPDATE candidates SET status = 'sent' WHERE id = ?", (sent,))
    await db.execute("INSERT INTO events (source, kind, dedupe_key, payload) VALUES ('stream:y', 'news', 'k2', ?)", (json.dumps({"title": "Trailer"}),))
    t = Triage(load_settings(), db, gate_returning(db, tmp_path, {"items": []}, calls), FakeMemory())
    await t.run()
    assert "Nordljus 2 trailer" in calls[0].prompt and "https://yt/x" in calls[0].prompt


def test_a_story_does_not_expire_on_its_publication_date():
    from agent.pipeline.triage import _expiry

    assert _expiry({"date": "2026-09-09"}, "Europe/Stockholm", "news") is None
    assert _expiry({"date": "2026-10-20"}, "Europe/Stockholm", "event").startswith("2026-10-20T21:59")
    assert _expiry({"deadline": "2026-10-23", "date": "2026-09-01"}, "Europe/Stockholm", "opportunity").startswith("2026-10-23")


async def test_a_booking_is_never_sent_as_its_raw_text(db, tmp_path):
    from agent.pipeline.outbox import AlreadySaid

    d, sent = await make_dispatcher(db, tmp_path, {"decisions": []})
    Clock.at = NOW.replace(hour=12)
    try:
        due = utc_iso(NOW.replace(hour=11))
        said = await db.execute("INSERT INTO bookings (kind, title, body, due_at, requested_by, fixed) VALUES ('promise', 'Något roligt (#B5, bokad)', 'Något roligt (#B5, bokad)', ?, 'assistant', 0)", (due,))
        broken = await db.execute("INSERT INTO bookings (kind, title, body, due_at, requested_by, fixed) VALUES ('reminder', 'R', 'Påminn om CV', ?, 'assistant', 1)", (due,))

        async def speak(instruction, about=frozenset()):
            if "#B" + str(said) in instruction:
                raise AlreadySaid()   # the chat had already said it
            raise RuntimeError("chat down")

        d.outbox.speak = speak
        await d.tick()
        assert sent == []  # 19 Oct: "Något roligt/genomarbetad idé efter tentan (#B5, bokad)" went out as its own message
        rows = {r["id"]: r for r in await db.fetchall("SELECT id, status, reason FROM bookings")}
        assert rows[said]["status"] == "sent" and "redan sagt" in rows[said]["reason"]
        assert rows[broken]["status"] == "planned"  # tried again soon, a few times
    finally:
        Clock.at = None


async def test_a_reminder_due_with_a_finding_goes_in_the_same_message(db, tmp_path):
    # 5 and 6 Nov: the desk put a thought with a booked reminder "so it is one message", and two went out 11 s apart
    d, sent = await make_dispatcher(db, tmp_path, {"decisions": []})
    Clock.at = NOW.replace(hour=12)
    try:
        due = utc_iso(NOW.replace(hour=11, minute=59))
        f = await add_candidate(db, "thought", "Reserv", "Sätt en reserv bland valen", {})
        await d.agenda.schedule_findings([f], NOW.replace(hour=11, minute=59))
        b = await db.execute("INSERT INTO bookings (kind, title, body, due_at, requested_by, fixed) VALUES "
                             "('reminder', 'Kurser', 'Planera vårens kurser', ?, 'owner', 1)", (due,))
        spoken = []

        async def speak(instruction, about=frozenset()):
            spoken.append((instruction, about))
            return [await db.execute("INSERT INTO messages (telegram_message_id, direction, text, origin) VALUES (3, 'out', 'x', 'proactive')")]

        d.outbox.speak = speak
        await d.tick()
        assert len(spoken) == 1 and "Sätt en reserv" in spoken[0][0] and "Planera vårens kurser" in spoken[0][0]
        assert f"#B{b}" in spoken[0][1]
        booking = await db.fetchone("SELECT status, message_id FROM bookings WHERE id = ?", (b,))
        assert booking["status"] == "sent" and booking["message_id"] is not None
        assert (await db.fetchone("SELECT status FROM candidates WHERE id = ?", (f,)))["status"] == "sent"
    finally:
        Clock.at = None


async def test_the_offices_questions_reach_a_quiet_owner_one_contact_at_a_time(db, tmp_path):
    from agent.items import Items

    d, _ = await make_dispatcher(db, tmp_path, {"decisions": []})
    said = []

    async def speak(instruction, about=frozenset()):
        said.append((instruction, set(about)))
        return [await db.execute("INSERT INTO messages (telegram_message_id, direction, text, origin) VALUES (1, 'out', 'q', 'proactive')")]

    d.outbox.speak = speak
    items = Items(db)
    goal = await items.create("aim", "Barnboken", "director", kind="project")
    q1 = await items.create("question", "Hur långt har du kommit med barnboken?", "director", kind="followup", owner="director", parent=goal,
                            data={"to": "owner", "why": "Planen för våren"})
    q2 = await items.create("question", "Finns ett datum från förlaget?", "director", kind="clarify", owner="director", parent=goal,
                            data={"to": "owner", "why": "Deadline"})
    q3 = await items.create("question", "Hur känns mängden meddelanden?", "manager", kind="check", owner="manager", data={"to": "owner", "why": "Takten"})
    assert await d._ask_items()
    [(text, about)] = said
    assert about == {f"#Q{q1}", f"#Q{q2}"} and "barnboken" in text   # two that belong together, in one message
    assert {(await items.get(q))["status"] for q in (q1, q2)} == {"asked"} and (await items.get(q3))["status"] == "open"
    assert not await d._ask_items()   # spread out: not again right away
    await db.kv_set("questions.last_contact", None)
    await db.execute("INSERT INTO messages (telegram_message_id, direction, text) VALUES (2, 'in', 'hej')")
    assert not await d._ask_items()   # the owner is here: the conversation takes it


async def test_a_question_the_writer_chose_not_to_ask_waits_a_day(db, tmp_path):
    from agent.items import Items

    d, _ = await make_dispatcher(db, tmp_path, {"decisions": []})
    calls = []

    async def speak(instruction, about=frozenset()):
        calls.append(set(about))
        return []   # "not yet": the context says after Armada

    d.outbox.speak = speak
    items = Items(db)
    q = await items.create("question", "Hur ser du på Audax?", "director", kind="intent", owner="director",
                           data={"to": "owner", "why": "R&D", "context": "Fråga tidigast efter Armada"})
    assert not await d._ask_items() and not await d._ask_items()
    assert calls == [{f"#Q{q}"}]   # once, not at every tick
    assert (await items.get(q))["status"] == "open"


async def test_a_guess_guides_the_desk_but_what_the_owner_said_binds(db, tmp_path):
    from datetime import time

    g = await add_candidate(db, "event", "G", "den fjärde", {})
    d0, sent0 = await make_dispatcher(db, tmp_path, {"decisions": [{"candidate_id": g, "decision": "now", "reason": "bäst i veckan"}]})
    d0.settings.daily_contacts, d0.settings.binding = 1, {"quiet_hours"}   # "one a day" is only the office's guess
    await db.execute("INSERT INTO messages (telegram_message_id, direction, origin, text, created_at) "
                     "VALUES (1, 'out', 'proactive', 'x', datetime('now', '-400 minutes'))")
    await d0.run()
    assert sent0 == ["den fjärde"]   # the desk judged it worth it, and a guess doesn't stop it

    a = await add_candidate(db, "event", "A", "kan vänta", {})
    u = await add_candidate(db, "event", "U", "brådskar", {}, latest_useful=utc_iso(NOW + timedelta(hours=3)))
    d, sent = await make_dispatcher(
        db, tmp_path,
        {"decisions": [{"candidate_id": a, "decision": "now", "reason": "x"}, {"candidate_id": u, "decision": "now", "reason": "y"}]})
    d.settings.daily_contacts, d.settings.binding = 3, {"quiet_hours", "daily_contacts", "bundle_times"}   # the owner said so
    for minutes in (300, 200):   # with the one above, three of the office's own contacts already today
        await db.execute("INSERT INTO messages (telegram_message_id, direction, origin, text, created_at) "
                         "VALUES (1, 'out', 'proactive', 'x', datetime('now', ?))", (f"-{minutes} minutes",))
    await d.run()
    assert sent == ["brådskar"]   # what is urgent goes through anyway
    held = await db.fetchone("SELECT status, deliver_at FROM candidates WHERE id = ?", (a,))
    assert held["status"] == "scheduled" and held["deliver_at"].startswith("2026-10-13")   # tomorrow morning

    b = await add_candidate(db, "event", "B", "till bunten", {})
    d2, sent2 = await make_dispatcher(db, tmp_path, {"decisions": [{"candidate_id": b, "decision": "now", "reason": "z"}]})
    d2.settings.bundle_times, d2.settings.binding = [time(17, 0)], {"quiet_hours", "bundle_times"}
    await d2.run()
    assert sent2 == []
    assert (await db.fetchone("SELECT deliver_at FROM candidates WHERE id = ?", (b,)))["deliver_at"].startswith("2026-10-12T15:00")  # 17:00 local (summer time)
    Clock.at = NOW.replace(hour=17, minute=1)
    try:
        await d2.tick()
    finally:
        Clock.at = None
    assert sent2 == ["till bunten"]


async def test_the_desk_sees_its_own_contacts_and_whether_they_were_answered_not_the_conversations_replies(db, tmp_path):
    d, _ = await make_dispatcher(db, tmp_path, {"decisions": []})
    rows = [("out", "proactive", 300), ("in", None, 280), ("in", None, 60), ("out", "chat", 59), ("out", "chat", 58)]
    for direction, origin, minutes in rows:
        await db.execute("INSERT INTO messages (telegram_message_id, direction, origin, text, created_at) "
                         "VALUES (1, ?, ?, 'x', datetime('now', ?))", (direction, origin, f"-{minutes} minutes"))
    activity = await d._activity()
    assert "own messages in the last 24 h: 1" in activity and "answered" in activity   # the owner wrote back
    assert "no answer" not in activity and "Replies in conversations the owner started, last 24 h: 2" in activity


async def test_something_saved_can_join_a_message_that_goes_out(db, tmp_path):
    calls = []
    saved = await add_candidate(db, "event", "Sparad", "från hyllan", {})
    await db.execute("UPDATE candidates SET status = 'shelved', tier = 'shelf' WHERE id = ?", (saved,))
    new = await add_candidate(db, "event", "Ny", "nytt fynd", {})
    d, sent = await make_dispatcher(db, tmp_path, {"decisions": [
        {"candidate_id": new, "decision": "now", "reason": "bra"},
        {"candidate_id": saved, "decision": "now", "reason": "passar ihop med det nya"}]}, calls)
    await d.run()
    assert "Saved for later" in calls[0].prompt and f"[id {saved}]" in calls[0].prompt
    assert "Silence is the default" not in calls[0].prompt and "A message is a notification" in calls[0].prompt
    assert len(sent) == 1 and "från hyllan" in sent[0] and "nytt fynd" in sent[0]   # one message carrying both
    assert (await db.fetchone("SELECT status FROM candidates WHERE id = ?", (saved,)))["status"] == "sent"


async def test_a_session_in_the_timetable_holds_nothing_back(db, tmp_path):
    # omgång 12 (9 Nov): a message is a notification read when it suits the owner; only the night and their own words hold
    from types import SimpleNamespace

    d, _ = await make_dispatcher(db, tmp_path, {"decisions": []})

    async def busy(at=None):
        return SimpleNamespace(quiet=False, current=SimpleNamespace(summary="Föreläsning", end=NOW + timedelta(hours=1)))

    d.schedule.availability = busy
    assert await d._hold_until(NOW.replace(hour=12)) is None
    assert not [c for c in await d.agenda.conflicts(NOW.replace(hour=12)) if "pågår" in c]


async def test_an_unclear_finding_is_checked_once_and_comes_back_to_the_desk(db, tmp_path):
    # omgång 12 (9 Nov): a meetup sat on the shelf "until its date is confirmed", and nobody was asked to confirm it
    import json as _json

    meetup = await add_candidate(db, "event", "AI-meetup i Stockholm", "Meetup på Luma, inget datum", {"relevance": "medium"},
                                 url="https://lu.ma/meetup")
    tagged = await add_candidate(db, "event", "CTF-kväll", "Okänt om den är öppen", {"check": "om anmälan är öppen"}, url="https://ctf")
    rounds = []

    def answer(task):
        if task.kind == "check":
            return {"confirmed": "Tis 18 nov 18:00, föranmälan på Luma.", "still_unclear": None, "verdict": "keep",
                    "why": "Kommande", "expires": "2026-11-18"}
        rounds.append(task.prompt)
        if len(rounds) == 1:
            return {"decisions": [{"candidate_id": meetup, "decision": "check", "unclear": "datum och föranmälan", "reason": "oklart"}]}
        return {"decisions": [{"candidate_id": c, "decision": "check", "unclear": "igen", "reason": "x"} for c in (meetup, tagged)]}

    calls = []
    d, sent = await make_dispatcher(db, tmp_path, answer, calls)
    await d.run()
    kinds = [c.kind for c in calls]
    assert kinds.count("check") == 2   # triage's named fact first, then the desk's
    checked = " ".join(c.prompt for c in calls if c.kind == "check")
    assert "om anmälan är öppen" in checked and "datum och föranmälan" in checked
    row = await db.fetchone("SELECT status, body, features FROM candidates WHERE id = ?", (meetup,))
    assert "Kontrollerat: Tis 18 nov 18:00" in row["body"] and _json.loads(row["features"])["checked"] == "datum och föranmälan"
    assert row["status"] == "sent" and len(sent) == 1   # a second 'check' on a checked finding sends it, said as it stands


async def test_the_shelf_is_judged_again_once(db):
    from agent.pipeline.outbox import reopen_shelf

    good = await add_candidate(db, "insight", "RoyalRoppers", "CTF-lag", {"relevance": "high"})
    weak = await add_candidate(db, "news", "Svagt", "x", {"relevance": "low"})
    await db.execute("UPDATE candidates SET status = 'shelved'")
    assert await reopen_shelf(db, "t", "ny bedömning") == 1 and await reopen_shelf(db, "t", "ny bedömning") == 0
    status = {r["id"]: r["status"] for r in await db.fetchall("SELECT id, status FROM candidates")}
    assert status == {good: "pending", weak: "shelved"}


async def test_nothing_goes_out_before_audax_knows_the_owner(tmp_path):
    """A new owner's first minutes ran on the example missions: what the desk picked for nobody waits on the shelf."""
    fresh = Database(tmp_path / "new.db")
    await fresh.open()
    a = await add_candidate(fresh, "event", "Hackathon", "Ett hackathon", {}, url="https://h")
    d, sent = await make_dispatcher(fresh, tmp_path, {"decisions": []}, owner_known=False)
    assert await d.outbox.deliver([await fresh.fetchone("SELECT * FROM candidates WHERE id = ?", (a,))]) == []
    assert not sent
    assert (await fresh.fetchone("SELECT status FROM candidates WHERE id = ?", (a,)))["status"] == "shelved"
    await known_owner(fresh)
    b = await add_candidate(fresh, "event", "Hackathon 2", "Ett till", {}, url="https://h2")
    await d.outbox.deliver([await fresh.fetchone("SELECT * FROM candidates WHERE id = ?", (b,))])
    assert len(sent) == 1
    await fresh.close()
