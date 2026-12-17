"""How the office's own contacts landed with the owner, judged from the outside (omgång 19, P4 and steg 0;
instance/granskning/2026-12-16-omgang-19-p4-utfall.md).

The contact ledger (agent/ledger.py) counts a contact as answered when the owner writes within some hours of it. One
reply then counts for several contacts, and "I don't understand" counts as success. Here a separate grader, not the
role that wrote the message, reads the conversation that followed and labels each contact by what the owner showed:

- useful: wanted it, acted on it, planned to, answered its question with something that moved things on
- unclear: didn't understand it
- wrong: corrected it
- unwanted: said they don't want this kind of thing
- silent: nothing the owner wrote responds to it

and gives the owner message that answers it (by what it is about, not by when it came), and what the owner did or
decided in the world because of it, or meant to and didn't. Contacts the owner ordered (a reminder, a watch) are
marked, since silence after them is normal: they are measured by whether the thing got done.

Shadow for now (steg 0): each night the contacts that are three days old or more and not yet graded are graded, so the
owner has had time to answer. Nothing reads the outcomes yet but the report; steg 3 lets them weigh in. Every contact
is graded once; a grader that fails leaves it for the next night.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from agent.assumptions import GAP
from agent.claude_gate import ClaudeGate, ClaudeTask, Priority
from agent.db import Database

log = logging.getLogger(__name__)
SETTLE = timedelta(days=3)    # the owner's time to answer before a contact is graded
BACK = timedelta(days=14)     # how far back an ungraded contact is still graded (missed nights)
LABELS = ("useful", "unclear", "wrong", "unwanted", "silent")
SCHEMA = {"type": "object", "properties": {"contacts": {"type": "array", "items": {"type": "object", "properties": {
    "contact": {"type": "integer"},
    "ordered": {"type": "boolean", "description": "the owner asked for exactly this (a reminder or a watch they ordered)"},
    "label": {"type": "string", "enum": list(LABELS)},
    "reply": {"type": ["integer", "null"], "description": "the M id of the owner message that responds to it, if any"},
    "action": {"type": ["string", "null"], "description": "what the owner did or decided in the world because of it, or meant to and didn't; null if nothing"},
    "why": {"type": "string", "description": "one short sentence"}},
    "required": ["contact", "ordered", "label", "reply", "action", "why"]}}}, "required": ["contacts"]}
PROMPT = """You grade how an assistant's own messages landed with its owner. You are not the assistant and judge it from
the outside, from what the owner wrote afterwards and did. For each contact marked GRADE, decide:

- useful: the owner showed it was of use: wanted it, acted on it, planned to, thanked it in substance, answered a
  question it asked with something that moved things on
- unclear: the owner did not understand it, or asked what it meant
- wrong: the owner corrected it (a wrong fact, a wrong assumption about them, something they had already ruled out)
- unwanted: the owner said they did not want this kind of thing
- silent: nothing in what the owner wrote responds to it. A reply to another contact does not count; the owner writing
  about something else does not count. Read what each owner message is about, and give it to the contact it answers.
  An owner message can answer several contacts only if it is about each of them.

"ordered" marks contacts the owner asked for (a reminder or a watch they ordered); label them like the rest.
"action": what the owner did or decided in the world because of the contact (applied, booked, contacted someone,
decided not to), or meant to do and did not; null if nothing.

The owner's aims, for context:
{aims}

The conversation (C = the assistant's own contacts, A = the assistant answering in chat, M = the owner; times are UTC;
[reply-to] and [reaction] are the owner's own marks on a message, and the surest signals there are):
{transcript}"""

def _sql(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")


def _at(s: str) -> datetime:
    return datetime.fromisoformat(s).replace(tzinfo=UTC)


async def contacts(db: Database, since: datetime, until: datetime) -> list[dict]:
    """The office's own contacts in a window: proactive messages, those sent close together as one."""
    rows = await db.fetchall("SELECT id, text, created_at FROM messages WHERE direction = 'out' AND origin = 'proactive' "
                             "AND created_at >= ? AND created_at < ? ORDER BY id", (_sql(since), _sql(until)))
    out: list[dict] = []
    for m in rows:
        if out and _at(m["created_at"]) - _at(out[-1]["last"]) <= GAP:
            out[-1]["ids"].append(m["id"])
            out[-1]["last"] = m["created_at"]
            out[-1]["text"] += "\n" + m["text"]
        else:
            out.append({"id": m["id"], "ids": [m["id"]], "at": m["created_at"], "last": m["created_at"], "text": m["text"]})
    return out


async def grade(db: Database, gate: ClaudeGate, now: datetime | None = None) -> int:
    """Grades the contacts that have settled and aren't graded yet. Returns how many were graded."""
    now = now or datetime.now(UTC)
    due = [c for c in await contacts(db, now - BACK, now - SETTLE)
           if not await db.fetchone("SELECT 1 FROM outcomes WHERE contact = ?", (c["id"],))]
    if not due:
        return 0
    first, last = _at(due[0]["at"]), now
    window = await contacts(db, first - timedelta(days=1), last)
    part = {i: c for c in window for i in c["ids"]}
    grading = {c["id"] for c in due}
    marks = {}
    for r in await db.fetchall("SELECT message_id, signal, value FROM feedback WHERE signal IN ('reply', 'reaction') "
                               "AND message_id IN (SELECT id FROM messages WHERE created_at >= ?)", (_sql(first - timedelta(days=1)),)):
        marks.setdefault(r["message_id"], []).append(f"[{'reply-to' if r['signal'] == 'reply' else 'reaction'}: {r['value']}]")
    lines, seen = [], set()
    for m in await db.fetchall("SELECT id, direction, text, created_at FROM messages WHERE created_at >= ? ORDER BY id",
                               (_sql(first - timedelta(days=1)),)):
        if m["id"] in part:
            c = part[m["id"]]
            if c["id"] in seen:
                continue
            seen.add(c["id"])
            own = " ".join(x for i in c["ids"] for x in marks.get(i, []))
            lines.append(f"{'GRADE ' if c['id'] in grading else ''}C{c['id']} {c['at'][:16]}: {c['text'][:1500]} {own}".rstrip())
        elif m["direction"] == "in":
            lines.append(f"M{m['id']} {m['created_at'][:16]}: {m['text'][:1200]}")
        else:
            lines.append(f"A{m['id']} {m['created_at'][:16]}: {m['text'][:400]} {' '.join(marks.get(m['id'], []))}".rstrip())
    aims = "\n".join(f"- #S{r['id']} {r['title']}" for r in await db.fetchall(
        "SELECT id, title FROM items WHERE form = 'aim' AND status NOT IN ('done', 'dropped') ORDER BY id")) or "(none)"
    r = await gate.run(ClaudeTask(kind="outcome_grade", prompt=PROMPT.format(aims=aims, transcript="\n\n".join(lines)),
                                  priority=Priority.BACKGROUND, model="sonnet", output_schema=SCHEMA, max_turns=3))
    graded = 0
    for x in (r.structured or {}).get("contacts", []):
        c = next((c for c in due if c["id"] == x.get("contact")), None)
        if c is None or x.get("label") not in LABELS:
            continue
        await db.execute("INSERT OR REPLACE INTO outcomes (contact, at, label, ordered, reply, action, why, run_id) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         (c["id"], c["at"], x["label"], int(bool(x.get("ordered"))), x.get("reply"), x.get("action"),
                          x.get("why"), r.run_id))
        graded += 1
    await db.conn.commit()
    if graded < len(due):
        log.info("outcomes: %d of %d settled contacts graded; the rest wait for the next night", graded, len(due))
    return graded


def estimate(useful: int, n: int) -> tuple[float, float, float]:
    """The share that is of use, from a neutral start (Beta(1, 1)): mean and a rough 90 % interval."""
    a, b = 1 + useful, 1 + n - useful
    mean = a / (a + b)
    sd = (a * b / ((a + b) ** 2 * (a + b + 1))) ** 0.5
    return mean, max(0.0, mean - 1.645 * sd), min(1.0, mean + 1.645 * sd)


async def report(db: Database, days: int = 28, now: datetime | None = None) -> str:
    """Numbers only: how the contacts landed, by kind and by source, with how sure that is."""
    now = now or datetime.now(UTC)
    rows = [dict(r) for r in await db.fetchall(
        "SELECT o.*, (SELECT c.kind FROM message_candidates mc JOIN candidates c ON c.id = mc.candidate_id "
        "  WHERE mc.message_id = o.contact LIMIT 1) AS kind, "
        "(SELECT coalesce(e.source, 'office') FROM message_candidates mc JOIN candidates c ON c.id = mc.candidate_id "
        "  LEFT JOIN events e ON e.id = c.event_id WHERE mc.message_id = o.contact LIMIT 1) AS source "
        "FROM outcomes o WHERE o.at >= ?", (_sql(now - timedelta(days=days)),))]
    if not rows:
        return f"Inga bedömda kontakter de senaste {days} dagarna."
    own = [r for r in rows if not r["ordered"]]
    count = lambda rs, label: sum(1 for r in rs if r["label"] == label)
    lines = [f"Senaste {days} dagarna: {len(rows)} kontakter bedömda, {len(rows) - len(own)} beställda.",
             "Egna: " + ", ".join(f"{label} {count(own, label)}" for label in LABELS)
             + f". Handlingar i världen: {sum(1 for r in rows if r['action'])}."]
    for key in ("kind", "source"):
        groups: dict[str, list[dict]] = {}
        for r in own:
            groups.setdefault(r[key] or ("office" if key == "source" else "övrigt"), []).append(r)
        lines.append(f"Per {'sort' if key == 'kind' else 'källa'} (nytta/antal, skattning [90 %]):")
        for name, rs in sorted(groups.items(), key=lambda g: -len(g[1])):
            mean, lo, hi = estimate(count(rs, "useful"), len(rs))
            bad = sum(count(rs, x) for x in ("unclear", "wrong", "unwanted"))
            lines.append(f"  {name[:40]}: {count(rs, 'useful')}/{len(rs)}, dåliga {bad}, {mean:.2f} [{lo:.2f}–{hi:.2f}]")
    return "\n".join(lines)


async def _main(days: int) -> None:
    from agent.config import load_settings

    db = Database(load_settings().database)
    await db.open()
    try:
        print(await report(db, days))
    finally:
        await db.close()


if __name__ == "__main__":   # ./deploy/audax outcomes [days] [friend]
    import asyncio
    import sys

    asyncio.run(_main(int(sys.argv[1]) if len(sys.argv) > 1 else 28))
