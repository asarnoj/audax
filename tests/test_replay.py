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


async def test_capture_brings_the_conversation_up_to_the_moment(tmp_path, monkeypatch):
    import gzip
    import os
    import shutil
    import sqlite3
    import subprocess

    import yaml

    import agent.replay as replay

    home = tmp_path / "home"
    (home / "data" / "backups").mkdir(parents=True)
    memory = home / "workspace" / "memory"
    memory.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(memory)], check=True)
    subprocess.run(["git", "-C", str(memory), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "m"],
                   check=True, env={**os.environ, "GIT_COMMITTER_DATE": "2030-01-01T00:00:00+00:00", "GIT_AUTHOR_DATE": "2030-01-01T00:00:00+00:00"})
    live = Database(home / "data" / "agent.db")
    await live.open()
    await live.insert("messages", telegram_message_id=0, direction="in", text="före", created_at="2030-01-02 01:00:00")
    for title in ("skickas 09", "skickas 14"):
        await live.insert("bookings", kind="reminder", title=title, body="b", due_at="2030-01-02T09:00:00+00:00", requested_by="owner",
                          created_at="2030-01-01 00:00:00")
    await live.close()
    backup = home / "data" / "backups" / "agent-2030-01-02.db"
    shutil.copy(home / "data" / "agent.db", backup)
    os.utime(backup, (1893552000, 1893552000))   # 2030-01-02 02:00 UTC
    live = Database(home / "data" / "agent.db")
    await live.open()
    for text, at in (("samma dag", "2030-01-02 10:00:00"), ("efter", "2030-01-02 23:00:00")):
        await live.insert("messages", telegram_message_id=0, direction="in", text=text, created_at=at)
    await live.execute("UPDATE bookings SET status = 'sent', sent_at = '2030-01-02 09:00:05' WHERE title = 'skickas 09'")
    await live.execute("UPDATE bookings SET status = 'sent', sent_at = '2030-01-02 14:00:05' WHERE title = 'skickas 14'")
    await live.insert("bookings", kind="promise", title="ny", body="b", due_at="2030-01-03T09:00:00+00:00", requested_by="assistant",
                      created_at="2030-01-02 11:00:00")
    from freezegun import freeze_time

    from agent.items import Items
    with freeze_time("2030-01-02 11:00:00"):
        aim = await Items(live).create("aim", "Mål", "director", kind="goal", owner="director")
    with freeze_time("2030-01-02 13:00:00"):
        await Items(live).update(aim, "director", status="paused", note="efter ögonblicket")
    await live.close()
    monkeypatch.setattr(replay, "HOME", home)
    monkeypatch.setattr(replay, "CASES", tmp_path / "cases")
    path = replay.capture("c", "2030-01-02 12:00:00", "chat", "hej")
    case = yaml.safe_load(path.read_text())
    assert case["input"] == "hej" and case["run"] == "chat"
    snap = tmp_path / "snap.db"
    with gzip.open(tmp_path / "cases" / case["snapshot"]) as src, open(snap, "wb") as dst:
        shutil.copyfileobj(src, dst)
    texts = [r[0] for r in sqlite3.connect(snap).execute("SELECT text FROM messages ORDER BY id")]
    assert texts == ["före", "samma dag"]   # the day's conversation up to the moment, and nothing after
    booked = dict(sqlite3.connect(snap).execute("SELECT title, status FROM bookings"))
    assert booked == {"skickas 09": "sent", "skickas 14": "planned", "ny": "planned"}   # as they stood at the moment
    assert sqlite3.connect(snap).execute("SELECT status FROM items").fetchall() == [("active",)]   # from the log, at the moment


def test_the_suite_holds_on_a_failing_case_but_not_on_a_target(tmp_path, monkeypatch):
    import yaml

    import agent.replay as replay

    monkeypatch.setattr(replay, "CASES", tmp_path)
    for name, target in (("a", ""), ("b", "steg 3")):
        (tmp_path / f"{name}.yaml").write_text(yaml.safe_dump({"name": name, "snapshot": "s", "memory": "m", "at": "2030-01-01 00:00:00",
                                                               "run": "manager", "target": target}))
    passed = {"a": True, "b": False}
    monkeypatch.setattr(replay, "run", lambda n, k, code: {"pass": passed[n], "passed": int(passed[n]), "k": 1, "cost": 0.1})
    assert replay.suite()
    passed["a"] = False
    assert not replay.suite()


async def test_a_replayed_task_is_told_its_moment():
    from agent.claude_gate import ClaudeTask, Priority
    from agent.replay import _Moment

    class Gate:
        paused = False

        async def run(self, task):
            return task

    moment = _Moment(Gate(), "2030-01-02 03:04:05")
    task = await moment.run(ClaudeTask(kind="manager", prompt="p", priority=Priority.BACKGROUND, system_prompt_append="rules"))
    assert task.system_prompt_append.startswith("rules") and "2030-01-02 03:04:05 UTC" in task.system_prompt_append
    assert moment.paused is False


async def test_a_replayed_chat_has_the_tools_it_has_in_operation(tmp_path):
    from agent.claude_gate import RunResult
    from agent.config import load_settings
    import agent.replay as replay

    class Memory:
        path = tmp_path

        def read(self, name):
            return ""

    seen = []

    class Gate:
        async def run(self, task):
            seen.append(task.allowed_tools)
            return RunResult(text="", structured={"message": "Klart."}, run_id=None)

    db = Database(tmp_path / "a.db")
    await db.open()
    try:
        await replay._role("chat", "Pausa", load_settings(), db, Gate(), Memory())
        assert any(t.endswith("__book") for t in seen[0]) and any(t.endswith("__situation") for t in seen[0])
    finally:
        await db.close()
