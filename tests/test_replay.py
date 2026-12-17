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


async def test_model_grader_sees_what_the_run_left(tmp_path):
    from agent.claude_gate import RunResult
    from agent.items import Items

    class Gate:
        async def run(self, task):
            self.prompt = task.prompt
            return RunResult(text="", structured={"pass": True, "why": "ok"})

    db = Database(tmp_path / "a.db")
    await db.open()
    try:
        aim = await Items(db).create("aim", "Ett mål", "director", kind="goal", owner="director")
        log = (await db.fetchone("SELECT max(id) AS n FROM item_log"))["n"]
        await Items(db).create("step", "Fråga om CV", "director", owner="assistant", parent=aim, review_at="2030-01-03",
                                 data={"action": "ask_owner", "done_when": "svar finns"})
        gate = Gate()
        case = Case(name="c", snapshot="s", memory="m", at="2030-01-02 22:00:00", run="director understand",
                    expect=[{"model": "plans a real step"}])
        assert [g["pass"] for g in await _grade(case, db, gate, [], log)] == [True]
        assert "created step" in gate.prompt and "dated 2030-01-03" in gate.prompt and f"under #{aim}" in gate.prompt
        assert "Ett mål" not in gate.prompt   # what was there before the run is not the run's
        assert "2030-01-02 22:00:00 UTC" in gate.prompt
    finally:
        await db.close()
