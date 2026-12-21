"""When to ask the owner: the value of information (omgång 19, steg 3; decision 3 in
instance/granskning/2026-12-17-omgang-19-ombyggnad.md §6).

A question costs the owner an interruption; an answer is worth what it changes. So a question is worth asking when
something the office leans on is uncertain and much depends on it, and not on a schedule. For each current belief that
is not the owner's own words, the code reckons:

- how sure it is: a Beta from a neutral start, each observation it cites and each decision leaning on it that was of
  use (agent/outcomes.py) counting for it, each that held back what the owner then wanted or sent what landed badly
  counting against it. Its uncertainty is the chance it is the wrong way round, min(p, 1 - p);
- what depends on it: the decisions that leaned on it in the last four weeks (agent/facit.py), as the rate it will go
  on being leaned on;
- the value of asking: the decisions in the next four weeks that would go the wrong way, uses times uncertainty.

Against that stands the cost of a question: the share of the office's own questions that did not land well (unclear,
wrong, unwanted or silent), from a neutral start. A question is worth asking when its value is greater. The belief's
owner sees those in its review, and puts the question (to: owner) with its guess, or says why not; the Assistant
asks it when it fits. Once asked about, a belief is not raised again until it changes.
"""

from __future__ import annotations

from agent.db import Database
from agent.facit import of
from agent.items import Items, ref

DAYS = 28
SHOWN = 3


def _observations(item: dict) -> int:
    return sum(1 for x in (item.get("observations") or "").splitlines() if x.strip())


async def cost(db: Database, days: int = 56) -> float:
    """The expected cost of putting a question to the owner: the share of the office's own questions that landed badly
    or not at all, from a neutral start."""
    r = await db.fetchone(
        "SELECT count(*) AS n, sum(o.label = 'useful') AS u FROM outcomes o WHERE o.ordered = 0 AND o.at >= datetime('now', ?) "
        "AND EXISTS (SELECT 1 FROM message_refs m WHERE m.message_id = o.contact AND (m.ref LIKE '#Q%' OR m.ref LIKE '#P%'))",
        (f"-{days} days",))
    return 1 - (1 + (r["u"] or 0)) / (2 + (r["n"] or 0))


async def worth_asking(db: Database, role: str | None = None) -> list[dict]:
    """The beliefs whose answer from the owner is worth more than the question costs, most worth first."""
    items = Items(db)
    price = await cost(db)
    rows = await db.fetchall(
        "SELECT u.belief_id, count(DISTINCT u.candidate_id) AS uses FROM belief_uses u JOIN items i ON i.id = u.belief_id "
        "WHERE i.form = 'belief' AND i.status = 'current' AND json_extract(i.source, '$.type') != 'owner' "
        + ("AND i.owner = ? " if role else "") + "AND u.created_at >= datetime('now', ?) GROUP BY u.belief_id",
        ((role,) if role else ()) + (f"-{DAYS} days",))
    out = []
    for r in rows:
        item = await items.get(r["belief_id"])
        if item is None:
            continue
        if await db.fetchone("SELECT 1 FROM items WHERE form = 'question' AND parent_id = ? AND status != 'dropped' "
                             "AND created_at >= ?", (item["id"], item["updated_at"])):
            continue   # asked about since it last changed
        f = await of(db, item["id"])
        good, bad = _observations(item) + f["answered"], f["wanted"] + f["unwanted"]
        p = (1 + good) / (2 + good + bad)
        doubt = min(p, 1 - p)
        value = r["uses"] * doubt
        if value > price:
            out.append({"item": item, "uses": r["uses"], "for": good, "against": bad, "p": p, "value": value, "cost": price})
    return sorted(out, key=lambda x: -x["value"])


async def for_review(db: Database, role: str) -> str:
    found = (await worth_asking(db, role))[:SHOWN]
    if not found:
        return ""
    lines = [f"- {ref(x['item'])} {x['item']['title'][:110]}: {x['uses']} beslut lutade sig mot den på {DAYS} dagar; "
             f"{x['for']} talar för och {x['against']} emot, så den håller med sannolikhet {x['p']:.2f}. "
             f"Värde {x['value']:.1f} felaktiga beslut mot frågans kostnad {x['cost']:.2f}." for x in found]
    return ("Värt att fråga ägaren (informationsvärde: uncertainty times the decisions resting on it, against what a "
            "question costs them, agent/voi.py). For each, put the question (`create` a question, to: owner, parent the "
            "belief, with your guess and what hangs on it) so the Assistant asks it when it fits; or answer this point "
            "with why not, if you can settle it otherwise. When they answer, change the belief to their words.\n" + "\n".join(lines))
