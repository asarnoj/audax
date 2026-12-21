import json
import random

import pytest

from agent import estimates
from agent.db import Database
from agent.items import Items


@pytest.fixture
async def db(tmp_path):
    d = Database(tmp_path / "t.db")
    await d.open()
    yield d
    await d.close()


async def contact(db, label, source="research:jobs", kind="opportunity", ordered=False, aim=None, action=None):
    e = await db.execute("INSERT INTO events (source, kind, dedupe_key, payload) VALUES (?, 'news', ?, '{}')", (source, str(random.random())))
    c = await db.execute("INSERT INTO candidates (event_id, kind, title, body) VALUES (?, ?, 't', '')", (e, kind))
    m = await db.execute("INSERT INTO messages (telegram_message_id, direction, origin, text, created_at) "
                         "VALUES (1, 'out', 'proactive', 'x', datetime('now', '-5 days'))")
    await db.execute("INSERT INTO message_candidates (message_id, candidate_id) VALUES (?, ?)", (m, c))
    if aim:
        await db.execute("INSERT INTO message_refs (message_id, ref) VALUES (?, ?)", (m, aim))
    await db.execute("INSERT INTO outcomes (contact, at, label, ordered, action) VALUES (?, datetime('now', '-5 days'), ?, ?, ?)",
                     (m, label, int(ordered), action))
    return c


async def test_the_desk_sees_the_estimate_of_a_candidates_kind_source_and_aim(db):
    for label in ("useful", "useful", "useful", "silent"):
        await contact(db, label, aim="#S6")
    for label in ("silent", "silent", "unwanted"):
        await contact(db, label, source="stream:events", kind="event")
    aim = await Items(db).create("aim", "Sommarjobb", "director", kind="goal", source={"type": "owner"})
    o = await Items(db).create("opportunity", "Praktik", "researcher", kind="job", parent=aim, data={"url": "https://x", "organization": "X"}, source={"type": "external", "url": "https://x"})
    e = await db.execute("INSERT INTO events (source, kind, dedupe_key, payload) VALUES ('research:jobs', 'news', 'new', '{}')")
    cand = await db.execute("INSERT INTO candidates (event_id, kind, title, body, features) VALUES (?, 'opportunity', 'ny', '', ?)",
                            (e, json.dumps({"opportunity": o})))
    rows = await estimates.graded(db)
    row = await db.fetchone("SELECT * FROM candidates WHERE id = ?", (cand,))
    line = await estimates.for_candidate(db, row, rows, random.Random(1))
    assert "source research:jobs: 3/4 till nytta" in line and f"aim #S{aim}: no outcomes yet" in line and "Draw:" in line
    nudge = await db.execute("INSERT INTO candidates (kind, title, body) VALUES ('nudge', 'Sista dag', '')")
    assert "outside it" in await estimates.for_candidate(db, await db.fetchone("SELECT * FROM candidates WHERE id = ?", (nudge,)), rows)


async def test_managers_report_has_the_estimates_and_ordered_contacts_by_whether_done(db):
    await contact(db, "useful", aim="#S6")
    await contact(db, "silent", ordered=True, action="anmälde sig till tentan")
    await contact(db, "silent", ordered=True)
    text = await estimates.report(db)
    assert "Egna kontakter: 1/1 till nytta" in text and "Per mål: #S6" in text
    assert "Beställda kontakter (mäts på om saken blev gjord, inte på svar): 2, med något gjort efteråt 1" in text
    assert "anmälde sig till tentan" in text


async def test_a_mission_shows_what_it_cost_per_contact_of_use(db):
    run = await db.execute("INSERT INTO claude_runs (kind, cost_usd) VALUES ('research', 3.0)")
    await db.execute("INSERT INTO research_runs (research_id, findings, run_id) VALUES ('jobs', 2, ?)", (run,))
    await contact(db, "useful")
    await contact(db, "silent")
    line = await estimates.per_mission(db, "jobs")
    assert "$3.00, 2 contacts graded, 1 of use, $3.00 per contact of use" in line
    assert "nothing reached the owner" in await estimates.per_mission(db, "events")
