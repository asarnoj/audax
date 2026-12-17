"""The log of what happened to the office's items: the truth they are a cache of (omgång 19, steg 1).

Every change to an item (aim, step, belief, ...) is one event in `item_events`, which is only ever added to. An event
holds the item's whole state after it (`after`) and before it (`before`), what was changed in the writer's words
(`changes`, `note`), who and which run, what led to it (`cause`: a message, a point, an outcome) and when it held
(`effective_at`, when that differs from when it was recorded). `apply` is the one way to change an item: the row and its
event are written in one transaction. The rows in `items` and `item_links` can therefore be rebuilt from the log at any
moment (`project`), which is what the night checks (`verify`) and what a replay of a past moment reads.

`item_log`, the history the roles and tools read, is a view of the log: the creates, updates and status changes.

History before the log (17 Dec) is kept as the events it was (without states), and each item and link then present has
one `start` event with its whole state: the log can't be filled in backwards.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime

from agent.db import Database

log = logging.getLogger(__name__)

COLUMNS = ("form", "kind", "title", "status", "owner", "parent_id", "source", "review_at", "valid_until", "data", "by", "run_id",
           "created_at", "updated_at")
OPS = ("start", "create", "update", "status", "link", "tally")
CHECK_KEY = "log.check"   # the night's comparison of the log with the rows


def _state(row) -> str | None:
    return json.dumps({c: row[c] for c in COLUMNS}, ensure_ascii=False) if row else None


async def apply(db: Database, item_id: int | None, op: str, by: str | None, sql: str, params: tuple = (), *,
                changes: dict | None = None, note: str | None = None, status: str | None = None, cause: str | None = None,
                effective_at: str | None = None) -> int:
    """Writes one change to an item and its event, in one transaction. `sql` is the write (an INSERT for a new item,
    with `item_id` None, or an UPDATE); the event holds the row as it stood before and after. Returns the item's id."""
    from agent.trail import current_run

    assert op in OPS, op
    conn = db.conn
    before = None
    if item_id is not None:
        async with conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)) as cur:
            before = await cur.fetchone()
    try:
        cur = await conn.execute(sql, params)
        if item_id is None:
            item_id = cur.lastrowid
        async with conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)) as c:
            after = await c.fetchone()
        await conn.execute(
            "INSERT INTO item_events (item_id, op, before, after, changes, note, status, by, run_id, cause, effective_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (item_id, op, _state(before), _state(after), json.dumps(changes, ensure_ascii=False, default=str) if changes else None,
             note, status, by, current_run.get(), cause, effective_at))
        await conn.commit()
    except BaseException:
        await conn.rollback()
        raise
    return item_id


async def link(db: Database, from_id: int, to_id: int, relation: str, by: str | None) -> bool:
    """A link between two items, with its event. False when it was already there."""
    from agent.trail import current_run

    conn = db.conn
    try:
        cur = await conn.execute("INSERT OR IGNORE INTO item_links (from_id, to_id, relation, by) VALUES (?, ?, ?, ?)",
                                 (from_id, to_id, relation, by))
        if cur.rowcount:
            async with conn.execute("SELECT * FROM item_links WHERE from_id = ? AND to_id = ? AND relation = ?",
                                    (from_id, to_id, relation)) as c:
                row = await c.fetchone()
            await conn.execute("INSERT INTO item_events (item_id, op, after, by, run_id) VALUES (?, 'link', ?, ?, ?)",
                               (from_id, json.dumps(dict(row), ensure_ascii=False), by, current_run.get()))
        await conn.commit()
    except BaseException:
        await conn.rollback()
        raise
    return bool(cur.rowcount)


async def project(db: Database, until: str | None = None) -> tuple[dict[int, dict], set[tuple]]:
    """The items and links as the log has them, at `until` (UTC, 'YYYY-MM-DD HH:MM:SS') or now."""
    cut, args = ("AND recorded_at <= ?", (until,)) if until else ("", ())
    items = {r["item_id"]: json.loads(r["after"]) for r in await db.fetchall(
        "SELECT item_id, after FROM item_events WHERE id IN (SELECT max(id) FROM item_events "
        f"WHERE after IS NOT NULL AND op != 'link' {cut} GROUP BY item_id)", args)}
    links = set()
    for r in await db.fetchall(f"SELECT after FROM item_events WHERE op = 'link' {cut}", args):
        a = json.loads(r["after"])
        links.add((a["from_id"], a["to_id"], a["relation"], a["by"], a["created_at"]))
    return items, links


async def verify(db: Database) -> dict:
    """The rows against the log: what differs. Kept for the health check; an empty `differ` is the only right answer."""
    items, links = await project(db)
    rows = {r["id"]: {c: r[c] for c in COLUMNS} for r in await db.fetchall("SELECT * FROM items")}
    stored = {(r["from_id"], r["to_id"], r["relation"], r["by"], r["created_at"]) for r in await db.fetchall("SELECT * FROM item_links")}
    differ = sorted(i for i in rows.keys() | items.keys() if rows.get(i) != items.get(i))
    result = {"at": datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S"), "items": len(rows), "links": len(stored),
              "differ": differ[:20], "links_differ": len(stored ^ links)}
    await db.kv_set(CHECK_KEY, json.dumps(result))
    if differ or result["links_differ"]:
        log.error("the items differ from their log: %s", result)
    return result


# The rows from the log, as it stood at :until. One definition, for the engine (`rebuild`) and for a replay's capture,
# which works on a plain sqlite3 copy.
REBUILD = [
    "DELETE FROM item_links",
    "DELETE FROM items",
    "INSERT INTO items (id, " + ", ".join(COLUMNS) + ") SELECT item_id, "
    + ", ".join(f"json_extract(after, '$.{c}')" for c in COLUMNS)
    + " FROM item_events WHERE id IN (SELECT max(id) FROM item_events WHERE after IS NOT NULL AND op != 'link' "
      "AND recorded_at <= :until GROUP BY item_id) ORDER BY item_id",
    "INSERT OR IGNORE INTO item_links (from_id, to_id, relation, by, created_at) SELECT json_extract(after, '$.from_id'), "
    "json_extract(after, '$.to_id'), json_extract(after, '$.relation'), json_extract(after, '$.by'), "
    "json_extract(after, '$.created_at') FROM item_events WHERE op = 'link' AND recorded_at <= :until ORDER BY id",
]
FOREVER = "9999-12-31 23:59:59"


async def rebuild(db: Database, until: str | None = None) -> None:
    """Writes `items` and `item_links` from the log (a replay of a past moment, or a repair)."""
    conn = db.conn
    try:
        await conn.execute("PRAGMA defer_foreign_keys = ON")   # checked at commit, when the rows are whole again
        for sql in REBUILD:
            await conn.execute(sql, {"until": until or FOREVER})
        await conn.commit()
    except BaseException:
        await conn.rollback()
        raise
