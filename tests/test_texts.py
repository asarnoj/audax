import pytest

from agent import texts
from agent.db import Database


@pytest.fixture
async def db(tmp_path):
    d = Database(tmp_path / "t.db")
    await d.open()
    yield d
    await d.close()


def test_a_section_is_changed_and_the_rest_of_the_file_stays(tmp_path):
    policy = tmp_path / "research" / "maps" / "jobs.md"
    policy.parent.mkdir(parents=True)
    policy.write_text("# Policy\n\n## Ton\nKort.\n\n## Rytm\nEtt fynd om dagen.\n")
    assert "replaced" in texts.edit(tmp_path, "researcher", "research/maps/jobs.md", "Ton", "Kort, svaret först.")
    text = policy.read_text()
    assert "svaret först" in text and "## Rytm\nEtt fynd om dagen." in text   # nothing else lost
    texts.edit(tmp_path, "researcher", "research/maps/jobs.md", "Nytt", "Ett nytt avsnitt.")
    assert policy.read_text().rstrip().endswith("## Nytt\nEtt nytt avsnitt.")
    texts.edit(tmp_path, "researcher", "research/maps/jobs.md", "Rytm", "")
    assert "Rytm" not in policy.read_text()


def test_only_the_owner_edits_and_never_a_view(tmp_path):
    with pytest.raises(texts.TextError, match="researcher's"):
        texts.edit(tmp_path, "director", "research/maps/jobs.md", "Läget", "x")
    for view in ("profile.md", "direction/now.md", "direction/person.md", "arbetsminne/director.md", "policy.md", "arbetsminne/manager.md"):   # written from the records
        with pytest.raises(texts.TextError, match="not one of the texts"):
            texts.edit(tmp_path, "director", view, "Vem", "x")
    with pytest.raises(texts.TextError, match="only grows"):
        texts.edit(tmp_path, "assistant", "lardomar.md", "Lärdomar", "x")
    with pytest.raises(texts.TextError):
        texts.edit(tmp_path, "researcher", "research/maps/../../x.md", "A", "x")
    assert texts.edit(tmp_path, "researcher", "research/maps/jobs.md", "Luckor och nästa steg", "- Myndigheter").startswith("research/maps/jobs.md")


def test_a_text_past_its_size_shows_in_its_owners_review(tmp_path):
    out = texts.edit(tmp_path, "assistant", "arbetsminne/assistant.md", "Fokus", "x" * 2500)
    assert "over its" in out
    assert texts.oversized(tmp_path, "assistant") == ["arbetsminne/assistant.md: 2523 chars, ~2000 is its size"]
    assert texts.oversized(tmp_path, "director") == []


async def test_the_office_text_tool(db, tmp_path):
    from agent.office_tools import office_tools

    tools = {t.name: t for t in office_tools(db, "assistant", memory=tmp_path)}
    out = await tools["text"].handler({"file": "arbetsminne/assistant.md", "section": "Ton", "text": "Kort, svaret först."})
    assert "added" in out["content"][0]["text"] and "## Ton\nKort, svaret först." in (tmp_path / "arbetsminne" / "assistant.md").read_text()
    out = await tools["text"].handler({"file": "direction/person.md", "section": "Vem", "text": "x"})
    assert "Not changed" in out["content"][0]["text"]
    assert "text" not in {t.name for t in office_tools(db, "assistant")}   # only with a memory to write in
    for role in ("director", "manager"):   # their texts are all views
        assert "text" not in {t.name for t in office_tools(db, role, memory=tmp_path)}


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


def test_the_working_memory_in_an_answer_changes_only_its_sections(tmp_path):
    wm = tmp_path / "arbetsminne" / "assistant.md"
    wm.parent.mkdir()
    wm.write_text("# Arbetsminne\n\n## Fokus\nTentan.\n\n## Väntar på\nInkubator-besked.\n")
    texts.working_memory(tmp_path, "assistant", [{"section": "Fokus", "text": "Google-beslutet (#S1)."}])
    assert wm.read_text() == "# Arbetsminne\n\n## Fokus\nGoogle-beslutet (#S1).\n\n## Väntar på\nInkubator-besked.\n"
    texts.working_memory(tmp_path, "assistant", [])
    assert "Inkubator-besked" in wm.read_text()
