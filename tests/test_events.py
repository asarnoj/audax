"""The log of what happened to the items, which the rows are a cache of (agent/events.py, omgång 19 steg 1)."""

import json
import sqlite3

import pytest
from freezegun import freeze_time

from agent import events
from agent.db import MIGRATIONS, Database
from agent.items import Items


@pytest.fixture
async def db(tmp_path):
    d = Database(tmp_path / "a.db")
    await d.open()
    yield d
    await d.close()


async def test_every_change_is_an_event_and_the_rows_are_what_the_log_says(db):
    items = Items(db)
    with freeze_time("2030-01-01 10:00:00"):
        aim = await items.create("aim", "Praktik", "director", kind="goal", owner="director", cause="#M5")
    with freeze_time("2030-01-02 10:00:00"):
        step = await items.create("step", "Fråga om CV", "director", owner="assistant", parent=aim,
                                  data={"action": "ask_owner", "done_when": "svar"}, review_at="2030-01-03")
        await items.update(aim, "director", data={"next_step": f"#T{step}"}, note="plan")
    with freeze_time("2030-01-03 10:00:00"):
        await items.update(step, "assistant", status="done", note="svar finns", effective_at="2030-01-02 21:00:00")
        await items.update(aim, "director", note="bara en anteckning")
        rule = await items.create("rule", "Inga banker", "manager", kind="drop", owner="manager",
                                  data={"condition": "bank", "action": "drop", "reason": "nej", "applies_to": "all"})
        await items.tally(rule, "hits")
    assert (await events.verify(db))["differ"] == [] and (await events.verify(db))["links_differ"] == 0
    rows = await db.fetchall("SELECT op, item_id, cause, effective_at FROM item_events ORDER BY id")
    assert [r["op"] for r in rows if r["op"] != "link"] == ["create", "create", "update", "status", "update", "create", "tally"]
    assert rows[0]["cause"] == "#M5" and any(r["effective_at"] == "2030-01-02 21:00:00" for r in rows)
    done = await db.fetchone("SELECT before, after FROM item_events WHERE op = 'status'")
    assert json.loads(done["before"])["status"] == "planned" and json.loads(done["after"])["status"] == "done"

    # the history the roles read is as it was: no tallies, no links
    history = await items.history(aim)
    assert [h["note"] for h in history] == ["skapad", "plan", "bara en anteckning"]
    assert len(await items.history(rule)) == 1

    # the items as they stood at a moment
    past, links = await events.project(db, "2030-01-02 12:00:00")
    assert past[step]["status"] == "planned" and rule not in past
    assert json.loads(past[aim]["data"]).get("next_step") == f"#T{step}"


async def test_a_past_moment_can_be_rebuilt_into_the_rows(db):
    items = Items(db)
    with freeze_time("2030-01-01 10:00:00"):
        aim = await items.create("aim", "Praktik", "director", kind="goal", owner="director")
    with freeze_time("2030-01-05 10:00:00"):
        await items.update(aim, "director", status="paused", note="vilar")
        later = await items.create("aim", "Senare", "director", kind="goal", owner="director")
    await events.rebuild(db, "2030-01-02 00:00:00")
    assert (await items.get(aim))["status"] == "active" and await items.get(later) is None
    await events.rebuild(db)
    assert (await items.get(aim))["status"] == "paused" and (await events.verify(db))["differ"] == []


async def test_a_change_that_fails_leaves_neither_row_nor_event(db):
    items = Items(db)
    aim = await items.create("aim", "Praktik", "director", kind="goal", owner="director")
    n = (await db.fetchone("SELECT count(*) AS n FROM item_events"))["n"]
    with pytest.raises(sqlite3.IntegrityError):
        await events.apply(db, aim, "update", "director", "UPDATE items SET parent_id = 999999 WHERE id = ?", (aim,))
    assert (await db.fetchone("SELECT count(*) AS n FROM item_events"))["n"] == n
    assert (await items.get(aim))["parent_id"] is None


async def test_the_history_before_the_log_is_kept_and_every_item_starts_from_its_state(tmp_path):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    for sql in MIGRATIONS[:35]:
        con.executescript(sql)
    con.execute("PRAGMA user_version = 35")
    con.execute("INSERT INTO items (id, form, kind, title, status, owner, data) VALUES (1, 'aim', 'goal', 'Praktik', 'active', 'director', '{}')")
    con.execute("INSERT INTO items (id, form, kind, title, status, owner, parent_id, data) "
                "VALUES (2, 'step', NULL, 'Steg', 'done', 'assistant', 1, '{\"action\": \"other\"}')")
    con.execute("INSERT INTO item_links (from_id, to_id, relation, by) VALUES (2, 1, 'mentions', 'director')")
    for item, status, changes, note in ((1, "active", '{"created": true}', "skapad"), (2, "planned", '{"created": true}', "skapad"),
                                        (2, "done", '{"status": "done"}', "klart"), (1, None, '{"next_step": "x"}', "plan")):
        con.execute("INSERT INTO item_log (item_id, by, status, changes, note) VALUES (?, 'director', ?, ?, ?)", (item, status, changes, note))
    before = con.execute("SELECT id, item_id, created_at, by, run_id, status, changes, note FROM item_log ORDER BY id").fetchall()
    con.commit()
    con.close()
    db = Database(path)
    await db.open()
    try:
        after = [tuple(r) for r in await db.fetchall("SELECT id, item_id, created_at, by, run_id, status, changes, note FROM item_log ORDER BY id")]
        assert after == before   # the same history, the same ids
        assert (await events.verify(db))["differ"] == [] and (await events.verify(db))["links_differ"] == 0
        await Items(db).update(1, "director", note="efter bytet")
        assert [h["note"] for h in await Items(db).history(1)] == ["skapad", "plan", "efter bytet"]
    finally:
        await db.close()


async def test_rows_that_differ_from_the_log_are_a_health_problem(db):
    from agent.inspect import LOG_PROBLEM, Inspector

    aim = await Items(db).create("aim", "Praktik", "director", kind="goal", owner="director")
    await events.verify(db)
    assert not [p for p in await Inspector(db).health() if p.startswith(LOG_PROBLEM)]
    await db.execute("UPDATE items SET title = 'ändrad utanför' WHERE id = ?", (aim,))   # what apply exists to prevent
    assert (await events.verify(db))["differ"] == [aim]
    assert [p for p in await Inspector(db).health() if p.startswith(LOG_PROBLEM)]
