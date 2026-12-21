import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from agent import views
from agent.claude_gate import ClaudeGate, RunResult
from agent.config import load_settings
from agent.db import Database
from agent.items import Items

NOW = datetime(2026, 12, 17, 9, 0, tzinfo=ZoneInfo("Europe/Stockholm"))


@pytest.fixture
async def db(tmp_path):
    d = Database(tmp_path / "t.db")
    await d.open()
    yield d
    await d.close()


async def records(db):
    items = Items(db)
    h = await items.create("belief", "Ramar gör kontakt lättare", "director", kind="hypothesis", owner="director",
                           source={"type": "inferred"}, data={"confidence": "low", "observations": "2026-12-01: sökte via formulär"})
    p = await items.create("belief", "Agerar när det finns ett datum", "director", kind="pattern", owner="director",
                           source={"type": "inferred"}, data={"observations": "2026-11-02: sökte samma dag"})
    q = await items.create("question", "Vad betyder 'igång' för appen?", "director", kind="clarify", owner="director",
                           review_at="2026-12-20", data={"to": "owner", "why": "planen hänger på det"})
    return h, p, q


async def test_now_and_the_working_memory_are_computed_from_the_records_and_the_latest_focus(db, tmp_path):
    h, p, q = await records(db)
    await db.execute("INSERT INTO claude_runs (kind, output, finished_at) VALUES ('director_understand', ?, '2026-12-16 03:00:00')",
                     (json.dumps({"working_memory": [{"section": "Fokus", "text": "Gammalt fokus"}]}),))
    await views.write_now(db, tmp_path, NOW)
    wm = (tmp_path / views.WORKING).read_text()
    assert "Gammalt fokus (satt 2026-12-16)" in wm   # a run from before the field: its working memory's focus
    await db.execute("INSERT INTO claude_runs (kind, output, finished_at) VALUES ('director_reflect', ?, '2026-12-17 03:00:00')",
                     (json.dumps({"focus": "Forskarlistan (#T9)", "summary": "x"}),))
    await views.write_now(db, tmp_path, NOW)
    now, wm = (tmp_path / views.NOW).read_text(), (tmp_path / views.WORKING).read_text()
    assert "Forskarlistan (#T9) (satt 2026-12-17)" in now and "Forskarlistan" in wm
    assert f"#U{h}" in now and f"#U{p}" in now and "## Datum" in now and f"2026-12-20 #Q{q}" in now
    assert f"#U{h}" in wm and f"#U{p}" not in wm   # the open hypotheses only
    assert views.HEADER in now and views.HEADER in wm


async def test_person_is_rewritten_only_when_a_belief_changed(db, tmp_path):
    h, p, _ = await records(db)
    calls = []

    async def runner(task, ws, on_rl):
        calls.append(task)
        return RunResult(text=f"# Personen\n\n## Vad hen vill\nHen agerar på datum (#U{p}), kanske på ramar (#U{h}); #U999.")

    gate = ClaudeGate(db, tmp_path, runner=runner)
    out = await views.write_person(db, gate, load_settings(), tmp_path)
    text = (tmp_path / views.PERSON).read_text()
    assert out.startswith("omskriven") and "#U999" in out   # a cited belief that doesn't hold is told
    assert text.startswith("# Personen\n" + views.HEADER) and "Ramar gör kontakt lättare" in calls[0].prompt
    assert await views.write_person(db, gate, load_settings(), tmp_path) == "oförändrad" and len(calls) == 1
    await Items(db).update(h, "director", data={"confidence": "medium"}, note="ett belägg till")
    assert (await views.write_person(db, gate, load_settings(), tmp_path)).startswith("omskriven") and len(calls) == 2


async def test_a_failed_narrative_leaves_the_old_one(db, tmp_path):
    await records(db)
    (tmp_path / "direction").mkdir()
    (tmp_path / views.PERSON).write_text("# Personen\ngammal\n")

    async def runner(task, ws, on_rl):
        return RunResult(text="Jag kan inte.")

    out = await views.write_person(db, ClaudeGate(db, tmp_path, runner=runner), load_settings(), tmp_path, force=True)
    assert out == "kunde inte skrivas" and (tmp_path / views.PERSON).read_text() == "# Personen\ngammal\n"


async def test_a_map_is_researchers_beliefs_about_the_mission_and_the_searches_read_its_gaps(db, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from agent import research, search_map

    monkeypatch.setattr(research, "load_research", lambda: [SimpleNamespace(id="jobs")])
    items = Items(db)
    f = await items.create("belief", "Scaleups publicerar på sina ATS-sidor", "researcher", kind="fact", owner="researcher",
                           source={"type": "inferred"}, data={"subject": "jobs", "observations": "2026-12-01: Ashby"})
    g = await items.create("belief", "RISE lägger ut sommarpraktik i jan–mars", "researcher", kind="hypothesis", owner="researcher",
                           source={"type": "inferred"}, data={"subject": "jobs", "confidence": "low"})
    await db.execute("INSERT INTO claude_runs (kind, output, finished_at) VALUES ('researcher_plan', ?, '2026-12-17 02:00:00')",
                     (json.dumps({"focus": "Scaleups först (#N1)"}),))
    await views.write(db, tmp_path, NOW, "researcher")
    jobs = (tmp_path / "research" / "maps" / "jobs.md").read_text()
    assert f"#U{f} Scaleups" in jobs and jobs.index(f"#U{f}") < jobs.index("## Luckor och nästa steg") < jobs.index(f"#U{g}")
    assert f"#U{g} RISE" in await search_map.gaps(tmp_path, "jobs")   # what the searches aim at
    wm = (tmp_path / views.RESEARCHER_WORKING).read_text()
    assert "Scaleups först (#N1)" in wm and f"#U{g}" in wm


async def test_the_assistants_working_memory_has_its_focus_promises_and_how_contacts_landed(db, tmp_path):
    await db.execute("INSERT INTO claude_runs (kind, output, finished_at) VALUES ('assistant_night', ?, '2026-12-17 01:00:00')",
                     (json.dumps({"working_memory": [{"section": "Pågående samtal", "text": "Impro (#U44)"}]}),))
    await db.execute("INSERT INTO bookings (due_at, title, body, status, kind, requested_by) VALUES ('2026-12-20T09:00:00+00:00', 'Påminn om stipendiet', 'x', 'planned', 'reminder', 'owner')")
    await db.execute("INSERT INTO messages (telegram_message_id, direction, origin, text, created_at) VALUES (1, 'out', 'proactive', 'Ett fynd', datetime('now'))")
    await views.write(db, tmp_path, NOW, "assistant")
    wm = (tmp_path / views.ASSISTANT_WORKING).read_text()
    assert "Impro (#U44) (satt 2026-12-17)" in wm   # a night pass from before the field: its threads
    assert "Påminn om stipendiet" in wm and "\"Ett fynd\" →" in wm
    assert views.is_view("research/maps/jobs.md") and views.is_view("arbetsminne/assistant.md")
