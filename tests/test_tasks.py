import pytest

from agent import docket, tasks
from agent.db import Database
from agent.items import Items


@pytest.fixture
async def db(tmp_path):
    d = Database(tmp_path / "t.db")
    await d.open()
    yield d
    await d.close()


async def test_a_role_runs_for_what_happened_and_not_otherwise(db):
    await db.execute("INSERT INTO claude_runs (kind, created_at) VALUES ('director_understand', datetime('now', '-1 day'))")
    await db.execute("INSERT INTO messages (telegram_message_id, direction, text) VALUES (1, 'in', 'jag har sökt praktiken')")
    aim = await Items(db).create("aim", "Sommarpraktik", "director", kind="goal", source={"type": "owner"}, review_at="2026-01-01")
    await docket.raise_point(db, "researcher", "q:1", "queries", "Sökfrågor som aldrig ger något", "[1] x", due="2026-01-02")
    found = await tasks.gather(db)
    kinds = {(t.role, t.kind) for t in found}
    assert ("director", "owner_words") in kinds and ("director", "aim_due") in kinds and ("researcher", "queries") in kinds
    assert ("manager", "desk_review") not in kinds   # the desk decided nothing: Manager has no reason to run
    runs = await tasks.plan(db, tasks=found)
    director = [r for r in runs if r["role"] == "director"]
    assert len(director) == 1 and [t["kind"] for t in director[0]["tasks"]] == ["aim_due", "owner_words"]   # the dated one first
    assert not [r for r in runs if r["role"] == "manager"]
    assert any(t.refs == [f"#S{aim}"] for t in found)


async def test_a_run_takes_tasks_until_its_budget_and_shares_neighbours(db):
    items = Items(db)
    goal = await items.create("aim", "Mål", "director", kind="goal", source={"type": "owner"}, data={"about": "x" * 500})
    found = [tasks.Task("director", "aim_due", "a", [f"#S{goal}"]), tasks.Task("director", "aim_due", "b", [f"#S{goal}"])]
    one = await tasks.plan(db, tasks=found, budget=10_000)
    assert len(one) == 1 and one[0]["context"] < 1200   # the shared record is read once
    two = await tasks.plan(db, tasks=[tasks.Task("director", "x", "a", text=800), tasks.Task("director", "x", "b", text=800)], budget=1000)
    assert len(two) == 2
    s = {"at": "2026-12-22T00:00", "runs": two, "actual": {"director": {"prompt": 160000}}}
    assert "director: 2 uppgifter i 2 körning(ar)" in tasks.words(s) and "manager: inga uppgifter" in tasks.words(s)
