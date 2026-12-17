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


async def test_a_cite_point_on_a_text_that_became_a_view_is_closed(db, tmp_path):
    from agent import docket, freshness

    await docket.raise_point(db, "director", "cite:direction/now.md", "cite", "Säger raderna i direction/now.md det de hänvisar till?", "x")
    await freshness.cite_points(db, tmp_path, "director")
    row = await db.fetchone("SELECT status FROM docket WHERE key = 'cite:direction/now.md'")
    assert row["status"] != "open"
