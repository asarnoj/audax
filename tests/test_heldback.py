import json

import pytest

from agent import heldback
from agent.db import Database


@pytest.fixture
async def db(tmp_path):
    d = Database(tmp_path / "t.db")
    await d.open()
    yield d
    await d.close()


async def booking(db, kind, due, status="planned", sent=None, latest=None):
    return await db.execute("INSERT INTO bookings (kind, title, body, due_at, latest_at, fixed, requested_by, status, sent_at) "
                            "VALUES (?, 't', 'b', datetime('now', ?), ?, ?, 'assistant', ?, ?)",
                            (kind, due, latest, int(kind == "reminder"), status, sent))


async def test_reminders_and_promises_go_by_their_time(db):
    late = await booking(db, "reminder", "-3 hours")                        # never sent
    ok = await booking(db, "reminder", "-3 hours", "sent", None)
    await db.execute("UPDATE bookings SET sent_at = datetime(due_at, '+10 minutes') WHERE id = ?", (ok,))
    moved = await booking(db, "promise", "-1 days", "sent")
    await db.execute("UPDATE bookings SET latest_at = datetime(due_at, '+2 hours'), sent_at = datetime(due_at, '+5 hours') WHERE id = ?", (moved,))
    await booking(db, "promise", "+2 hours")                                # not yet due
    refs = [m["ref"] for m in await heldback.check(db)]
    assert refs == [f"#B{late}", f"#B{moved}"]


async def test_what_was_ordered_is_held_back_unless_it_reached_the_owner_another_way(db):
    nudge = await db.execute("INSERT INTO candidates (kind, title, body, status) VALUES ('nudge', 'Praktik', '', 'dropped')")
    report = await db.execute("INSERT INTO candidates (kind, title, body, status, features) VALUES ('watch_report', 'Så bevakar jag', '', 'dropped', ?)",
                              (json.dumps({"wanted": 7}),))
    e = await db.execute("INSERT INTO events (source, kind, dedupe_key, payload) VALUES ('wanted:7', 'news', 'k', '{}')")
    await db.execute("INSERT INTO candidates (event_id, kind, title, body, status) VALUES (?, 'news', 'Nyheten', '', 'sent')", (e,))
    waiting = await db.execute("INSERT INTO candidates (kind, title, body, status, created_at) VALUES ('watch_report', 'Ser inte', '', 'pending', datetime('now', '-2 days'))")
    misses = {m["ref"]: m["miss"] for m in await heldback.check(db)}
    assert f"#F{nudge}" in misses and f"#F{report}" not in misses   # the wanted's own finding reached the owner, and it waits no more
    assert misses[f"#F{waiting}"].startswith("väntar sedan")


async def test_a_deadline_that_passed_without_its_nudge_reaching_the_owner(db):
    cid = await db.execute("INSERT INTO candidates (kind, title, body, status) VALUES ('nudge', 'Ansökan', '', 'scheduled')")
    a = await db.execute("INSERT INTO items (form, kind, title, status, owner, data) VALUES ('aim', 'pursuit', 'Ansökan', 'missed', 'assistant', ?)",
                         (json.dumps({"deadline": "2026-12-20", "nudge_candidate_id": cid}),))
    misses = await heldback.check(db)
    assert any(m["ref"] == f"#S{a}" and f"#F{cid}" in m["miss"] for m in misses)
    assert "inget" in heldback.words([]) and f"#S{a}" in heldback.words(misses)
