import pytest

from agent.db import Database


@pytest.fixture
async def db(tmp_path):
    d = Database(tmp_path / "t.db")
    await d.open()
    yield d
    await d.close()


async def test_the_old_portfolio_moves_into_the_missions_once(db):
    from agent import routines
    from agent.research import RUNS_KEY, load_research

    await routines.put_mission(db, {"id": "jobs", "goal": "Praktik"}, "system")
    for q, status, runs in (("sommarjobb IT", "active", 4), ("gammal", "retired", 9), ("trainee 2027", "active", 0)):
        await db.execute("INSERT INTO scout_queries (mission, query, status, runs) VALUES ('jobs', ?, ?, ?)", (q, status, runs))
    assert await routines.import_queries(db) == ["jobs"]
    await routines.refresh(db)
    assert load_research()[0].queries == ("sommarjobb IT", "trainee 2027")
    assert await db.kv_get(RUNS_KEY.format(id="jobs")) == {"sommarjobb IT": 4, "trainee 2027": 0}
    assert await routines.import_queries(db) == []   # once
