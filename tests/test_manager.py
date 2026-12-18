import subprocess
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from agent import trail
from agent.claude_gate import ClaudeGate, RunResult
from agent.config import load_settings
from agent.db import Database
from agent.manager import Manager
from agent.memory import MemoryRepo

NOW = datetime(2026, 10, 12, 3, 30, tzinfo=ZoneInfo("Europe/Stockholm"))


@pytest.fixture
async def env(tmp_path, monkeypatch):
    mem = tmp_path / "memory"
    mem.mkdir()
    (mem / "policy.md").write_text("# Policy\nkallstart\n")
    subprocess.run(["git", "init", "-q"], cwd=mem, check=True)
    research = None

    db = Database(tmp_path / "t.db")
    await db.open()
    trail.attach(db)
    yield db, MemoryRepo(mem), research
    trail.attach(None)
    trail.current_run.set(None)
    await db.close()


async def begin(db) -> None:
    """A run in progress, so Manager's account has somewhere to go (as when the gate runs it)."""
    trail.current_run.set(await db.execute("INSERT INTO claude_runs (kind) VALUES ('manager')"))


async def account(db) -> str:
    return (await db.fetchone("SELECT summary FROM claude_runs ORDER BY id DESC LIMIT 1"))["summary"] or ""


def manager(db, memory, tmp_path, structured=None):
    async def runner(task, ws, on_rl):
        return RunResult(text="", structured=structured)

    return Manager(load_settings(), db, ClaudeGate(db, tmp_path, runner=runner), memory)


BASE = {"summary": "", "checkin": False,
        "desk_review": {"sampled": 3, "followed_policy": True, "notes": ""}}


async def test_apply_keeps_its_account_on_the_run_and_writes_the_policy_from_its_records(env, tmp_path):
    import json

    from agent.items import Items

    db, memory, _ = env
    await begin(db)
    u = await Items(db).create("belief", "Vill ha korta meddelanden", "assistant", kind="preference",
                               source={"type": "owner", "quote": "kort tack"}, data={"area": "communication"})
    p = await Items(db).create("belief", "Frågor med konkret ämne får svar", "manager", kind="practice", owner="manager",
                               source={"type": "inferred"}, data={"observations": "2026-10-11: fyra svar"})
    await db.execute("UPDATE claude_runs SET kind = 'manager', output = ?, finished_at = '2026-10-12 01:00:00'",
                     (json.dumps({"focus": "Nytt läge: mer feedback."}),))
    m = manager(db, memory, tmp_path)
    await m.apply({**BASE, "summary": "Justerade tempo."}, NOW)

    policy = (memory.path / "policy.md").read_text()
    assert "Nytt läge: mer feedback." in policy and f"#U{u} Vill ha korta" in policy and f"#U{p} Frågor med konkret" in policy
    assert policy.index(f"#U{u}") < policy.index(f"#U{p}")   # the owner's own words first
    log = await account(db)
    assert log.startswith("Justerade tempo.")
    assert not (memory.path / "journal").exists() and not (memory.path / "changelog.md").exists()
    assert await memory.changed_files() == []  # committed


async def test_proposal_flow_one_at_a_time(env, tmp_path):
    db, memory, _ = env
    m = manager(db, memory, tmp_path)
    proposal = {"kind": "other", "title": "Tystare kvällar", "description": "Inga utskick efter 21 på vardagar?"}
    await m.apply({**BASE, "proposal": proposal}, NOW)
    await m.apply({**BASE, "proposal": {**proposal, "title": "Ett till"}}, NOW)  # only one open proposal at a time
    assert (await db.fetchone("SELECT count(*) AS n FROM proposals"))["n"] == 1

    q = await m.next_question()
    assert q["type"] == "proposal" and "Tystare kvällar" in q["text"]
    await m.mark_asked(q, None)
    assert await m.next_question() is None  # waiting for the answer
    assert "tar med det" in await m.decide_proposal(q["id"], True)
    assert "redan avgjort" in await m.decide_proposal(q["id"], False)


async def test_note_goes_through_the_desk_and_the_spot_check_is_logged(env, tmp_path):
    db, memory, _ = env
    await begin(db)
    m = manager(db, memory, tmp_path)
    await m.apply({**BASE, "thoughts": [{"kind": "working_on", "title": "Färre jobbtips", "thought": "Jag skickar lite färre jobbtips nu.",
                                         "why_them": "du svarar sällan på dem"}],
                   "desk_review": {"sampled": 5, "followed_policy": False, "notes": "skickade sent på kvällen trots policyn"}}, NOW)
    row = await db.fetchone("SELECT kind, status, body FROM candidates")
    assert (row["kind"], row["status"]) == ("thought", "pending")  # the dispatcher decides when
    assert "gled från policyn: skickade sent på kvällen" in await account(db)


async def test_checkin_is_queued_as_question(env, tmp_path):
    db, memory, _ = env
    m = manager(db, memory, tmp_path)
    await m.apply({**BASE, "checkin": True}, NOW)
    q = await m.next_question()
    assert q["type"] == "checkin" and "Lagom" in q["options"]
    await m.mark_asked(q, None)
    assert await m.next_question() is None


async def test_run_end_to_end_with_fake_claude(env, tmp_path):
    db, memory, _ = env
    m = manager(db, memory, tmp_path, structured={**BASE, "summary": "Inget att ändra än, för lite data."})
    out = await m.run()
    assert out["summary"].startswith("Inget att ändra") and (await account(db)).startswith("Inget att ändra")
    assert await db.kv_get("manager.last_run") is not None


async def test_manager_shelf_posts_and_questions(env, tmp_path):
    db, memory, _ = env
    shelved = await db.execute("INSERT INTO candidates (kind, title, body, status) VALUES ('event', 'Hack', 'b', 'shelved')")
    sent = await db.execute("INSERT INTO candidates (kind, title, body, status) VALUES ('event', 'X', 'b', 'sent')")
    from agent.posts import Posts

    note = await Posts(db).send("assistant", "manager", "note", "längd", verbatim="det där var för långt", from_owner=True)
    m = manager(db, memory, tmp_path)
    m._seen_posts = [note]
    await m.apply({**BASE, "posts": [{"to": "director", "kind": "note", "body": "Alex verkar stressad"}], "resurface": [shelved, sent]}, NOW)

    st = {r["id"]: r["status"] for r in await db.fetchall("SELECT id, status FROM candidates")}
    assert st == {shelved: "pending", sent: "sent"}  # only shelved items can be resurfaced
    assert await Posts(db).inbox("manager") == []  # read, so handled
    assert [p["body"] for p in await Posts(db).inbox("director")] == ["Alex verkar stressad"]



async def test_manager_owns_the_schedule_but_not_the_owners_bookings(env, tmp_path):
    from agent.agenda import Agenda
    from agent.config import load_settings
    from agent.schedule import Schedule

    db, memory, _ = env
    await begin(db)

    class Clock(Schedule):
        def now(self):
            return NOW

        async def slots(self, start, end, include_not_mine=False):
            return []

    agenda = Agenda(db, Clock(load_settings(), db, []))
    planned = await db.execute("INSERT INTO candidates (kind, title, body, status, deliver_at) VALUES ('event', 'Hack', 'b', 'scheduled', '2026-10-12T10:00:00+00:00')")
    own, _ = await agenda.book("reminder", "Google", "Sök Google", NOW.replace(day=12, hour=9), "assistant", fixed=True)
    m = manager(db, memory, tmp_path)
    m.agenda = agenda
    changes = []
    await m.apply({**BASE, "agenda_changes": [
        {"id": f"#F{planned}", "action": "move", "at": "2026-10-13 09:00", "reason": "för tätt i dag"},
        {"id": f"#B{own}", "action": "cancel", "reason": "onödig"},
    ]}, NOW)
    assert (await db.fetchone("SELECT deliver_at FROM candidates WHERE id = ?", (planned,)))["deliver_at"].startswith("2026-10-13T07:00")
    assert (await db.fetchone("SELECT status FROM bookings WHERE id = ?", (own,)))["status"] == "planned"  # the owner's own: fixed
    assert "bara ägaren kan stryka" in await account(db)


async def test_manager_sees_what_a_planned_thought_says_and_its_sender_hears_when_it_is_cancelled(env, tmp_path):
    from agent.agenda import Agenda
    from agent.config import load_settings
    from agent.schedule import Schedule

    db, memory, _ = env
    await begin(db)

    class Clock(Schedule):
        def now(self):
            return NOW

        async def slots(self, start, end, include_not_mine=False):
            return []

    agenda = Agenda(db, Clock(load_settings(), db, []))
    thought = await db.execute(
        "INSERT INTO candidates (kind, title, body, features, status, deliver_at) VALUES ('thought', 'Kopplingen till språkappen', "
        "'Rättelse: kärnan är inlärarmodellering, inte samtal', '{\"from\": \"director\"}', 'scheduled', '2026-10-12T10:00:00+00:00')")
    view = await agenda.upcoming(7, content=True)
    assert "(från director)" in view and "inlärarmodellering" in view
    assert "inlärarmodellering" not in await agenda.upcoming(7)   # the others see the titles
    m = manager(db, memory, tmp_path)
    m.agenda = agenda
    await m.apply({**BASE, "agenda_changes": [{"id": f"#F{thought}", "action": "cancel", "reason": "samma som i går"}]}, NOW)
    assert (await db.fetchone("SELECT status FROM candidates WHERE id = ?", (thought,)))["status"] == "shelved"
    post = await db.fetchone("SELECT * FROM posts WHERE recipient = 'director' ORDER BY id DESC LIMIT 1")
    assert post["sender"] == "manager" and f"#F{thought}" in post["body"] and "samma som i går" in post["body"]
