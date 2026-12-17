"""A role's texts become records (agent/migrate_views.py, omgång 19 steg 2)."""

import json

from agent import migrate_views
from agent.db import Database
from agent.items import Items

PROPOSAL = {
    "role": "director", "at": "2030-01-01 10:00", "texts": {"direction/person.md": 100},
    "focus": "Sommarjobbet (#S6).",
    "claims": [
        {"file": "direction/person.md", "section": "Hur", "claim": "Skickar sista kvällen", "where": "restates", "ids": ["#U2"], "why": "står i #U2"},
        {"file": "direction/person.md", "claim": "Bygger egna triggers", "where": "new", "ids": [], "why": "ingen post",
         "belief": {"kind": "pattern", "title": "Bygger egna triggers mot glömska", "subject": "påminnelser", "confidence": "medium",
                    "observations": "2030-01-01: tre beställda påminnelser (#B1)"}},
        {"file": "direction/person.md", "claim": "Gissning", "where": "new", "ids": [], "why": "ingen post",
         "belief": {"kind": "hypothesis", "title": "En gissning ägaren stryker", "subject": "x", "confidence": "low", "observations": ""}},
        {"file": "arbetsminne/director.md", "claim": "Hög ribba ger uppskjutande", "where": "supports", "ids": ["#U2"], "why": "nytt stöd",
         "belief": {"kind": "pattern", "title": "", "observations": "2030-01-01: Google missad (#S9)"}},
        {"file": "direction/now.md", "claim": "Datum 5 jan", "where": "computed", "ids": ["#T3"], "why": "datum"},
    ],
}


def test_the_review_says_where_each_claim_goes_in_swedish():
    text = migrate_views.review(PROPOSAL)
    assert "| blir en ny uppfattning | 2 |" in text and "**Bygger egna triggers mot glömska** (pattern, medium)" in text
    assert "Skickar sista kvällen → #U2 (finns redan som post)" in text and "Sommarjobbet (#S6)." in text


async def test_apply_writes_the_approved_beliefs_and_support_and_leaves_out_the_rest(tmp_path, monkeypatch):
    from agent import config

    db = Database(tmp_path / "data" / "agent.db")
    await db.open()
    existing = await Items(db).create("belief", "Skickar sista kvällen", "director", kind="pattern", owner="director",
                                      source={"type": "observed"}, data={"observations": "2029-12-01: CV sent (#S1)"})
    await db.close()
    PROPOSAL["claims"][3]["ids"] = [f"#U{existing}"]
    path = tmp_path / "p.json"
    path.write_text(json.dumps(PROPOSAL))

    class S:
        database = tmp_path / "data" / "agent.db"
    monkeypatch.setattr(migrate_views, "load_settings", lambda: S)
    out = await migrate_views.apply(path, skip={2})
    db = Database(S.database)
    await db.open()
    try:
        [made] = out["created"]
        b = await Items(db).get(made)
        assert b["title"] == "Bygger egna triggers mot glömska" and b["kind"] == "pattern" and b["owner"] == "director"
        assert (await db.fetchone("SELECT cause FROM item_events WHERE item_id = ? AND op = 'create'", (made,)))["cause"] == "migration:p.json"
        assert "Google missad" in (await Items(db).get(existing))["observations"] and out["supported"] == [existing]
        assert not await db.fetchone("SELECT 1 FROM items WHERE title = 'En gissning ägaren stryker'")
    finally:
        await db.close()
