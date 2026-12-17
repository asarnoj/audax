"""Replay's code graders (agent/replay.py): they read the sandbox's database after the run."""

from agent.db import Database
from agent.replay import Case, _grade


async def test_point_and_sql_graders(tmp_path):
    db = Database(tmp_path / "a.db")
    await db.open()
    try:
        await db.insert("docket", role="director", key="time:7", kind="timing", title="t", basis="b", decision="changed", status="answered")
        case = Case(name="c", snapshot="s", memory="m", at="2030-01-02 03:04:05", run="director understand", expect=[
            {"point": {"key": "time:7", "decision": ["changed", "done"]}},
            {"point": {"key": "time:8", "decision": ["changed"]}},
            {"sql": {"query": "SELECT count(*) FROM docket WHERE created_at <= :at", "equals": 0}},
            {"sql": {"query": "SELECT count(*) FROM item_log WHERE id > :log", "max": 0}},
        ])
        got = [g["pass"] for g in await _grade(case, db, None, [], 0)]
        assert got == [True, False, False, True]   # the row was made before `at` (2030)
    finally:
        await db.close()
