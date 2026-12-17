"""The week's numbers, measured against the rebuild's baseline (omgång 19, steg 0).

The rebuild (instance/granskning/2026-12-17-omgang-19-ombyggnad.md) changes one thing at a time and measures each step
against the same numbers: what the office costs and where it goes, how much of its own work exists only because two
versions of something drift apart, how large a role's context and the prompts are, and how its own contacts landed
(agent/outcomes.py). Each night `keep` stores the numbers once a week has passed since the last; `report` shows the
newest week beside the one before.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

from agent.db import Database

WEEK = timedelta(days=7)   # mechanics: how often the numbers are kept
UPKEEP = ("director_understand", "director_reflect", "researcher_plan", "manager", "assistant_night", "audit")
SEARCH = ("research",)
FACING = ("chat", "deliver")   # what the owner meets
DRIFT = ("cite", "stale", "aging", "audit")   # points that exist because two versions of something drift apart
ENGINE = Path(__file__).resolve().parent
CLOCK = re.compile(r"datetime\.now\(|date\.today\(|time\.time\(|datetime\.utcnow\(")
CONSTANT = re.compile(r"^[A-Z][A-Z_0-9]* *(?::[^=]+)?= *(?:timedelta\(|-?[0-9])", re.M)


def _sql(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")


async def measure(db: Database, days: int = 7, now: datetime | None = None) -> dict:
    """One instance's numbers over the last `days`."""
    now = now or datetime.now(UTC)
    since = _sql(now - timedelta(days=days))
    cost = {r["kind"]: r["usd"] or 0.0 for r in await db.fetchall(
        "SELECT kind, sum(cost_usd) AS usd FROM claude_runs WHERE created_at >= ? GROUP BY kind", (since,))}
    part = lambda kinds: round(sum(v for k, v in cost.items() if k in kinds), 2)
    points = {r["kind"]: r["n"] for r in await db.fetchall(
        "SELECT kind, count(*) AS n FROM docket WHERE created_at >= ? GROUP BY kind", (since,))}
    context = await db.fetchone(
        "SELECT avg(context_tokens) AS n FROM claude_runs WHERE kind = 'director_understand' AND created_at >= ? AND context_tokens > 0",
        (since,))
    graded = await db.fetchall("SELECT label, ordered, action FROM outcomes WHERE at >= ?", (since,))
    own = [r for r in graded if not r["ordered"]]
    return {
        "cost": round(sum(cost.values()), 2), "upkeep": part(UPKEEP), "search": part(SEARCH), "facing": part(FACING),
        "points": sum(points.values()), "drift": sum(v for k, v in points.items() if k in DRIFT),
        "director_context": round(context["n"] or 0),
        "own": len(own), "useful": sum(1 for r in own if r["label"] == "useful"),
        "bad": sum(1 for r in own if r["label"] in ("unclear", "wrong", "unwanted")),
        "ordered": len(graded) - len(own), "actions": sum(1 for r in graded if r["action"]),
    }


def engine(root: Path = ENGINE) -> dict:
    """The engine's own size: the same for every instance on the same code."""
    code = [p.read_text() for p in root.rglob("*.py")]
    prompts = list((root / "prompts").glob("*.md"))
    return {
        "prompt_chars": sum(len(p.read_text()) for p in prompts), "prompt_files": len(prompts),
        "constants": sum(len(CONSTANT.findall(c)) for c in code),
        "clock_sites": sum(len(CLOCK.findall(c)) for c in code),
    }


async def keep(db: Database, days: int = 7, now: datetime | None = None) -> bool:
    """Stores the numbers when a week has passed since the last time. True when it did."""
    now = now or datetime.now(UTC)
    last = await db.fetchone("SELECT max(at) AS at FROM baseline")
    if last["at"] and datetime.fromisoformat(last["at"]).replace(tzinfo=UTC) > now - WEEK + timedelta(hours=1):
        return False
    data = {**await measure(db, days, now), **engine()}
    await db.execute("INSERT OR REPLACE INTO baseline (at, days, data) VALUES (?, ?, ?)", (_sql(now), days, json.dumps(data)))
    return True


LINES = [   # Swedish labels, in the order of the baseline table
    ("cost", "Kostnad totalt", "$"), ("upkeep", "– underhåll", "$"), ("search", "– sökning", "$"), ("facing", "– det ägaren möter", "$"),
    ("points", "Punkter", ""), ("drift", "– för att två versioner glider isär", ""),
    ("director_context", "Directors sammanhang per körning (tokens)", ""),
    ("own", "Egna kontakter (bedömda)", ""), ("useful", "– med nytta", ""), ("bad", "– oklara, fel eller inte önskade", ""),
    ("ordered", "Beställda kontakter", ""), ("actions", "Handlingar i världen efter kontakt", ""),
    ("prompt_chars", "Prompter (tecken)", ""), ("prompt_files", "Promptfiler", ""), ("constants", "Konstanter i koden", ""),
    ("clock_sites", "Ställen som läser klockan direkt", ""),
]


async def report(db: Database, now: datetime | None = None) -> str:
    """The newest kept week beside the one before, and this week so far."""
    rows = await db.fetchall("SELECT at, days, data FROM baseline ORDER BY at DESC LIMIT 2")
    current = {**await measure(db, 7, now), **engine()}
    cols = [("hittills", current)] + [(r["at"][:10], json.loads(r["data"])) for r in rows]
    fmt = lambda v, unit: "–" if v is None else (f"${v:.2f}" if unit == "$" else str(v))
    lines = ["Senaste 7 dagarna | " + " | ".join(name for name, _ in cols)]
    for key, label, unit in LINES:
        lines.append(f"{label} | " + " | ".join(fmt(d.get(key), unit) for _, d in cols))
    return "\n".join(lines)


async def _main() -> None:
    from agent.config import load_settings

    db = Database(load_settings().database)
    await db.open()
    try:
        print(await report(db))
    finally:
        await db.close()


if __name__ == "__main__":   # ./deploy/audax baseline [friend]
    import asyncio

    asyncio.run(_main())
