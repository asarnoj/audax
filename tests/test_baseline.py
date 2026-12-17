"""The week's numbers against the rebuild's baseline (agent/baseline.py)."""

import json
from datetime import UTC, datetime, timedelta

from agent import baseline
from agent.db import Database


async def test_the_week_is_measured_by_where_the_cost_goes_and_how_contacts_landed(tmp_path):
    db = Database(tmp_path / "a.db")
    await db.open()
    try:
        now = datetime(2030, 1, 10, 22, 0, tzinfo=UTC)
        day = lambda d: (now - timedelta(days=d)).strftime("%Y-%m-%d %H:%M:%S")
        for kind, usd, ctx, d in (("director_understand", 1.0, 80000, 1), ("director_understand", 1.0, 60000, 2),
                                  ("research", 0.5, 0, 1), ("chat", 0.25, 0, 1), ("triage", 0.1, 0, 1),
                                  ("research", 9.0, 0, 20)):   # three weeks ago: not this week
            await db.insert("claude_runs", kind=kind, cost_usd=usd, context_tokens=ctx, created_at=day(d))
        for kind in ("cite", "stale", "planless"):
            await db.insert("docket", role="director", key=f"{kind}:1", kind=kind, title="t", created_at=day(1))
        for label, ordered, action in (("useful", 0, "sökte"), ("silent", 0, None), ("wrong", 0, None), ("silent", 1, None)):
            m = await db.insert("messages", telegram_message_id=0, direction="out", text="x", created_at=day(4))
            await db.insert("outcomes", contact=m, at=day(4), label=label, ordered=ordered, action=action)
        m = await baseline.measure(db, 7, now)
        assert (m["cost"], m["upkeep"], m["search"], m["facing"]) == (2.85, 2.0, 0.5, 0.25)
        assert (m["points"], m["drift"], m["director_context"]) == (3, 2, 70000)
        assert (m["own"], m["useful"], m["bad"], m["ordered"], m["actions"]) == (3, 1, 1, 1, 1)
    finally:
        await db.close()


async def test_the_numbers_are_kept_once_a_week(tmp_path):
    db = Database(tmp_path / "a.db")
    await db.open()
    try:
        now = datetime(2030, 1, 10, 22, 0, tzinfo=UTC)
        assert await baseline.keep(db, now=now)
        assert not await baseline.keep(db, now=now + timedelta(days=1))
        assert await baseline.keep(db, now=now + timedelta(days=7))
        rows = await db.fetchall("SELECT data FROM baseline")
        assert len(rows) == 2 and json.loads(rows[0]["data"])["prompt_files"] > 0
        assert "Kostnad totalt" in await baseline.report(db, now + timedelta(days=7))
    finally:
        await db.close()
