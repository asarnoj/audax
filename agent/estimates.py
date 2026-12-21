"""What the outcomes say, as estimates with their uncertainty (omgång 19, steg 3; instance/granskning/2026-12-16-omgang-19-p4-utfall.md).

The outside grader (agent/outcomes.py) labels each of the office's own contacts by how it landed. From those labels
the code keeps, per kind of contact, per source and per aim, the share that was of use: a Beta posterior from a
neutral start (Beta(1, 1)), so a group with three contacts says little and shows it. These are evidence for the
decisions the roles already make, never a ceiling:

- the desk sees, beside each candidate, the estimate for its kind, source and aim, and weighs it against what an
  interruption costs. A wide estimate is a reason to try now and then (a Thompson draw: the code draws from the
  posterior, and a high draw says this is a time to try), since what is never sent can never prove good;
- outside the estimate: what the owner ordered, a deadline of their own aims, and their own words about pace and
  quiet. Those bind as before;
- contacts the owner ordered are measured by whether the thing got done, not by an answer;
- Manager reads the estimates where it read the ledger's counts; Researcher sees what each mission costs per contact
  of use.

The labels replace the old "answered within twelve hours", which counted one reply for several contacts and
"I don't understand" as success.
"""

from __future__ import annotations

import json
import random
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from agent.db import Database
from agent.ledger import KINDS
from agent.outcomes import LABELS, estimate

DAYS = 56            # how far back the outcomes are read: the owner's recent ways, with enough contacts to say anything
BAD = ("unclear", "wrong", "unwanted")
OUTSIDE = ("nudge", "watch_report")   # made from the owner's own dates and orders: not weighed by the estimate


def _kind(kind: str | None) -> str:
    return KINDS.get(kind, "fynd") if kind else "annat"


async def graded(db: Database, days: int = DAYS, now: datetime | None = None) -> list[dict]:
    """Every graded contact in the window, with its kind, source and aims."""
    now = now or datetime.now(UTC)
    rows = [dict(r) for r in await db.fetchall(
        "SELECT o.*, (SELECT c.kind FROM message_candidates mc JOIN candidates c ON c.id = mc.candidate_id "
        "  WHERE mc.message_id = o.contact LIMIT 1) AS ckind, "
        "(SELECT coalesce(e.source, 'kontoret') FROM message_candidates mc JOIN candidates c ON c.id = mc.candidate_id "
        "  LEFT JOIN events e ON e.id = c.event_id WHERE mc.message_id = o.contact LIMIT 1) AS source, "
        "(SELECT group_concat(ref) FROM message_refs WHERE message_id = o.contact AND ref LIKE '#S%') AS aims "
        "FROM outcomes o WHERE o.at >= ? ORDER BY o.contact", ((now - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S"),))]
    for r in rows:
        r["kind"] = _kind(r["ckind"])
        r["source"] = r["source"] or "kontoret"
        r["aims"] = [a for a in (r["aims"] or "").split(",") if a]
    return rows


def _line(rs: list[dict]) -> str:
    useful = sum(r["label"] == "useful" for r in rs)
    mean, lo, hi = estimate(useful, len(rs))
    bad = sum(r["label"] in BAD for r in rs)
    return f"{useful}/{len(rs)} till nytta, {mean:.2f} [{lo:.2f}–{hi:.2f}]" + (f", {bad} oklara/fel/oönskade" if bad else "")


def _groups(rows: list[dict], key) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for r in rows:
        for k in key(r):
            out.setdefault(k, []).append(r)
    return out


async def aim_of(db: Database, features: dict) -> str | None:
    """The aim a candidate serves, where its records say so: its opportunity's or step's parent."""
    for key in ("opportunity", "step"):
        if features.get(key):
            r = await db.fetchone("SELECT parent_id FROM items WHERE id = ?", (int(str(features[key]).lstrip("#OT")),))
            if r and r["parent_id"]:
                return f"#S{r['parent_id']}"
    return None


async def for_candidate(db: Database, row, rows: list[dict], rng: random.Random | None = None) -> str:
    """The estimate line the desk sees beside one candidate."""
    features = json.loads(row["features"] or "{}")
    if row["kind"] in OUTSIDE or features.get("wanted"):
        return "estimate: outside it (the owner ordered this, or it is a date of their own)"
    own = [r for r in rows if not r["ordered"]]
    source = (await db.fetchone("SELECT source FROM events WHERE id = ?", (row["event_id"],)) or {"source": None})["source"] if row["event_id"] else None
    aim = await aim_of(db, features)
    parts, specific = [], None
    for label, rs in (("kind " + _kind(row["kind"]), [r for r in own if r["kind"] == _kind(row["kind"])]),
                      ("source " + (source or "kontoret"), [r for r in own if r["source"] == (source or "kontoret")]),
                      *((("aim " + aim, [r for r in own if aim in r["aims"]]),) if aim else ())):
        if rs:
            parts.append(f"{label}: {_line(rs)}")
            specific = rs
        else:
            parts.append(f"{label}: no outcomes yet")
    group = specific or own
    useful = sum(r["label"] == "useful" for r in group)
    draw = (rng or random).betavariate(1 + useful, 1 + len(group) - useful)
    overall = estimate(sum(r["label"] == "useful" for r in own), len(own))[0]
    try_it = draw >= overall
    return ("estimate: " + "; ".join(parts) + f". Draw: {'try' if try_it else 'no reason to try'} "
            f"({draw:.2f} against {overall:.2f} for all own contacts)")


async def overall(db: Database, rows: list[dict] | None = None) -> str:
    rows = rows if rows is not None else await graded(db)
    own = [r for r in rows if not r["ordered"]]
    if not own:
        return f"No graded contacts in {DAYS} days yet: every estimate starts neutral."
    return f"All own contacts, {DAYS} days: {_line(own)}."


async def report(db: Database, tz: str = "UTC", days: int = DAYS) -> str:
    """For Manager, in place of the ledger's counts: how the office's own contacts land, per kind, source, aim, time
    and length, with how sure that is; and whether what the owner ordered got done."""
    rows = await graded(db, days)
    if not rows:
        return f"Utfallen: inga bedömda kontakter de senaste {days} dagarna. Varje skattning börjar neutral."
    own = [r for r in rows if not r["ordered"]]
    ordered = [r for r in rows if r["ordered"]]
    lines = [f"Utfallen, {days} dagar (bedömda utifrån, en grupp med få kontakter säger lite och har brett intervall; evidens, inte mål):",
             f"- Egna kontakter: {_line(own)}." if own else "- Inga egna kontakter bedömda.",
             "  " + ", ".join(f"{label} {sum(r['label'] == label for r in own)}" for label in LABELS)]
    times = {r["contact"]: r for r in [dict(x) for x in await db.fetchall(
        f"SELECT id AS contact, created_at, length(text) AS n FROM messages WHERE id IN ({','.join('?' * len(own))})",
        tuple(r["contact"] for r in own))]} if own else {}

    def hour(r) -> list[str]:
        if r["contact"] not in times:
            return []
        h = datetime.fromisoformat(times[r["contact"]]["created_at"][:19]).replace(tzinfo=UTC).astimezone(ZoneInfo(tz)).hour
        return ["morgon" if h < 10 else "dag" if h < 17 else "kväll"]

    def length(r) -> list[str]:
        n = times.get(r["contact"], {}).get("n") or 0
        return ["kort (<300)" if n < 300 else "mellan (300–700)" if n <= 700 else "lång (>700)"]

    for title, key in (("Per sort", lambda r: [r["kind"]]), ("Per källa", lambda r: [r["source"]]),
                       ("Per mål", lambda r: r["aims"]), ("Per tid", hour), ("Per längd", length)):
        groups = _groups(own, key)
        if groups:
            lines.append(f"- {title}: " + "; ".join(f"{k}: {_line(v)}" for k, v in sorted(groups.items(), key=lambda g: -len(g[1]))[:8]))
    if ordered:
        done = sum(1 for r in ordered if r["action"])
        lines.append(f"- Beställda kontakter (mäts på om saken blev gjord, inte på svar): {len(ordered)}, med något gjort efteråt {done}.")
    acts = [r for r in rows if r["action"]]
    if acts:
        lines.append("- Det ägaren gjorde i världen efter en kontakt: " + "; ".join(f"C{r['contact']} {r['action'][:80]}" for r in acts[-6:]))
    return "\n".join(lines)


async def per_mission(db: Database, mission: str, days: int = 28) -> str:
    """What a search mission cost and what came of it: the chain from its runs to the outcomes of what it found."""
    since = (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    cost = (await db.fetchone(
        "SELECT coalesce(sum(c.cost_usd), 0) AS c FROM research_runs r JOIN claude_runs c ON c.id = r.run_id "
        "WHERE r.research_id = ? AND r.created_at >= ?", (mission, since)))["c"]
    rows = [r for r in await graded(db, days) if r["source"] == f"research:{mission}" and not r["ordered"]]
    useful = sum(r["label"] == "useful" for r in rows)
    return (f"Cost and use, {days} days: ${cost:.2f}, {len(rows)} contacts graded, {useful} of use"
            + (f", ${cost / useful:.2f} per contact of use" if useful else (", nothing of use yet" if rows else ", nothing reached the owner"))
            + ". Few contacts are weak evidence, but enough to propose less or an end.")
