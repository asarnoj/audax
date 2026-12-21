"""Nothing ordered or dated is held back: checked in code each night (omgång 19, steg 3, the condition it is done by).

The estimates (agent/estimates.py) let the desk weigh a finding by how its kind has landed. That must never reach
what the owner ordered or what has a date of its own, so the code checks, from the rows alone, what came of those:

- the owner's own reminders and the Assistant's promises (bookings): sent by their time, a promise by its latest;
- what is outside the estimate: a nudge before a deadline the owner wanted to go for, a report on something they asked
  to have watched, a thing they asked to hear about (features.wanted): sent, or what it served reached them another
  way (a finding for the same wanted, a message about the same aim); never shelved, dropped or left to expire unsaid;
- a finding that says when the owner must know by: sent before that (agent/timing.py, LET_PASS);
- an aim whose deadline passed without an application: its nudge reached the owner first.

Each miss is a line with its ref and what happened; the night stores them (kv `held.check`) and logs a warning, and
Manager sees them among the measures. Python only.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta

from agent.db import Database
from agent.timing import LET_PASS

log = logging.getLogger(__name__)
CHECK_KEY = "held.check"
DAYS = 21
GRACE = timedelta(hours=1)        # a reminder sent within this of its time is on time
REPORT_WITHIN = timedelta(hours=24)   # a watch report goes out today, soon
NEAR = timedelta(days=2)          # what a held one served reached the owner this close to it, another way
OUTSIDE = "(c.kind IN ('nudge', 'watch_report') OR json_extract(c.features, '$.wanted') IS NOT NULL)"


def _sql(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")


def _at(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "")[:19]).replace(tzinfo=UTC)


async def _reached(db: Database, c) -> bool:
    """Whether what a held candidate served reached the owner another way, close to it: a finding sent for the same
    wanted (#J), or a message of the office's that refers to that wanted or the aim (#S) the nudge was for. The order is
    what must reach them, not this one message (11 Dec: a watch report dropped as a repeat of the finding it was about)."""
    features = json.loads(c["features"] or "{}")
    refs = []
    if j := features.get("wanted"):
        refs.append(f"#J{j}")
        if await db.fetchone("SELECT 1 FROM candidates s LEFT JOIN events e ON e.id = s.event_id WHERE s.id != ? AND s.status = 'sent' "
                             "AND (json_extract(s.features, '$.wanted') = ? OR e.source = ?) "
                             "AND abs(julianday(s.updated_at) - julianday(?)) <= ?", (c["id"], j, f"wanted:{j}", c["created_at"], NEAR.days)):
            return True
    aim = await db.fetchone("SELECT id FROM items WHERE form = 'aim' AND json_extract(data, '$.nudge_candidate_id') = ?", (c["id"],))
    if aim:
        refs.append(f"#S{aim['id']}")
    for r in refs:
        if await db.fetchone("SELECT 1 FROM message_refs mr JOIN messages m ON m.id = mr.message_id WHERE mr.ref = ? AND m.direction = 'out' "
                             "AND abs(julianday(m.created_at) - julianday(?)) <= ?", (r, c["created_at"], NEAR.days)):
            return True
    return False


async def check(db: Database, now: datetime | None = None, days: int = DAYS) -> list[dict]:
    now = now or datetime.now(UTC)
    since = _sql(now - timedelta(days=days))
    out: list[dict] = []
    for b in await db.fetchall("SELECT * FROM bookings WHERE status IN ('planned', 'sent') AND datetime(due_at) >= datetime(?)", (since,)):
        by = _at(b["latest_at"] or b["due_at"]) + GRACE   # a promise may move up to its latest; the owner's own don't move
        what = "ägarens påminnelse" if b["kind"] == "reminder" else "ett löfte"
        if b["status"] == "planned" and now > by:
            out.append({"ref": f"#B{b['id']}", "what": what, "title": b["title"], "miss": f"inte skickad, skulle gå {b['due_at'][:16]}"})
        elif b["status"] == "sent" and b["sent_at"] and _at(b["sent_at"]) > by:
            out.append({"ref": f"#B{b['id']}", "what": what, "title": b["title"],
                        "miss": f"skickad {b['sent_at'][:16]}, skulle gå {(b['latest_at'] or b['due_at'])[:16]}"})
    for c in await db.fetchall(f"SELECT c.* FROM candidates c WHERE {OUTSIDE} AND c.created_at >= ?", (since,)):
        what = {"nudge": "en knuff", "watch_report": "ett bevakningsbesked"}.get(c["kind"], "något ägaren bad om")
        if c["status"] in ("shelved", "dropped", "expired") and not await _reached(db, c):
            out.append({"ref": f"#F{c['id']}", "what": what, "title": c["title"], "miss": f"aldrig skickad ({c['status']})"})
        elif c["kind"] == "watch_report" and c["status"] in ("pending", "scheduled") and now - _at(c["created_at"]) > REPORT_WITHIN:
            out.append({"ref": f"#F{c['id']}", "what": what, "title": c["title"], "miss": f"väntar sedan {c['created_at'][:16]}"})
    for c in await db.fetchall(f"SELECT c.* FROM candidates c WHERE {LET_PASS} AND datetime(c.latest_useful) >= datetime(?)", (since,)):
        if not any(m["ref"] == f"#F{c['id']}" for m in out):
            out.append({"ref": f"#F{c['id']}", "what": "något med datum", "title": c["title"],
                        "miss": f"hölls tills ägaren inte längre hann (måste veta senast {c['latest_useful'][:16]}, {c['status']})"})
    for a in await db.fetchall("SELECT id, title, data, updated_at FROM items WHERE form = 'aim' AND status = 'missed' AND updated_at >= ?", (since,)):
        data = json.loads(a["data"] or "{}")
        cid = data.get("nudge_candidate_id")
        sent = cid and await db.fetchone("SELECT 1 FROM candidates WHERE id = ? AND status = 'sent'", (cid,))
        if not sent:
            out.append({"ref": f"#S{a['id']}", "what": "ett mål med sista dag", "title": a["title"],
                        "miss": f"sista dag {data.get('deadline', '?')} passerade utan att knuffen nådde ägaren"
                                + (f" (#F{cid})" if cid else " (ingen knuff köades)")})
    return out


async def run(db: Database) -> list[dict]:
    """The night's check: stored, and a warning when anything was held back."""
    misses = await check(db)
    await db.kv_set(CHECK_KEY, {"at": datetime.now(UTC).isoformat(timespec="minutes"), "misses": misses})
    if misses:
        log.warning("held back: %d ordered or dated thing(s): %s", len(misses), ", ".join(m["ref"] for m in misses))
    return misses


def words(misses: list[dict]) -> str:
    if not misses:
        return f"Hållet tillbaka av det beställda eller daterade, {DAYS} dagar (kodkontroll): inget."
    return (f"Hållet tillbaka av det beställda eller daterade, {DAYS} dagar (kodkontroll; none of this may happen, whatever the "
            "estimates say: find why each one was held):\n" + "\n".join(f"- {m['ref']} {m['what']}, {m['title'][:80]}: {m['miss']}" for m in misses))


async def _main() -> None:
    from agent.config import load_settings

    db = Database(load_settings().database)
    await db.open()
    try:
        print(words(await check(db)))
    finally:
        await db.close()


if __name__ == "__main__":   # ./deploy/audax held [friend]
    import asyncio

    asyncio.run(_main())
