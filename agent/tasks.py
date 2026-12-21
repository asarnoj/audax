"""The queue of tasks (omgång 19, steg 4; instance/granskning/2026-12-21-omgang-19-steg4-uppgifter.md).

A role runs because something happened, not because the clock says so, and reads what the task needs, not everything.
A task has a reason (what happened), a role, the records it is about and the views it needs. The points (agent/docket.py)
are tasks already: each open one is a task. To them the code adds what happened since the role last ran:

- the owner wrote: Director understands what was said, with the records it touches;
- an aim, step or experiment reached its review day: its owner looks at it, with its neighbours;
- a search ran: Researcher plans that mission, with its map;
- the desk decided: Manager spot-checks the decisions;
- the conversation went on: the Assistant folds it and keeps its promises.

A role without tasks does not run. A run takes a role's tasks in order (the earliest last day first, then value) until
its context budget is full; neighbours shared by two tasks are read once. Director's reflection stays the one review of
the whole picture, on a day Director sets itself.

This is the shadow (step 1 of the switch): the queue is built each night and stored with what it would have run beside
what the roles read, and nothing runs from it yet.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from agent.db import Database
from agent.items import Items

log = logging.getLogger(__name__)
SHADOW_KEY = "queue.shadow"
PROMPTS = Path(__file__).parent / "prompts"
CORE = {"director": ("director.md", "director_understand.md"), "manager": ("manager.md",),
        "assistant": ("assistant_night.md",), "researcher": ("researcher.md",)}
RUN_KIND = {"director": "director_understand", "manager": "manager", "assistant": "assistant_night", "researcher": "researcher_plan"}
BUDGET = 60_000   # characters of task context in one run beside the core prompt; measured in the shadow before it binds
REF = re.compile(r"#([A-Z])(\d+)")
FAR = "9999-12-31"


@dataclass
class Task:
    role: str
    kind: str
    why: str
    refs: list[str] = field(default_factory=list)
    views: list[str] = field(default_factory=list)
    due: str | None = None
    value: float = 0.0
    point: int | None = None
    text: int = 0   # characters the task brings beyond its records (messages, decisions)

    def key(self) -> tuple:
        return (self.due or FAR, -self.value)


async def _last_run(db: Database, kind: str) -> str:
    r = await db.fetchone("SELECT max(created_at) AS t FROM claude_runs WHERE kind = ?", (kind,))
    return r["t"] or "1970-01-01 00:00:00"


async def gather(db: Database, now: datetime | None = None) -> list[Task]:
    """Every task there is now: the open points, and what happened since each role last ran."""
    from agent import docket

    now = now or datetime.now(UTC)
    today = now.date()
    out: list[Task] = []
    for role in CORE:
        for p in await docket.open_points(db, role, today):
            out.append(Task(role, p["kind"], p["title"], json.loads(p["refs"] or "[]"), due=p["due"], value=p["weight"] or 0,
                            point=p["id"], text=len(p["basis"] or "")))
    since = {role: await _last_run(db, kind) for role, kind in RUN_KIND.items()}
    words = await db.fetchall("SELECT id, text FROM messages WHERE direction = 'in' AND created_at > ? ORDER BY id", (since["director"],))
    if words:
        out.append(Task("director", "owner_words", f"ägaren har skrivit {len(words)} meddelanden sedan förra förståelsen",
                        [f"#M{w['id']}" for w in words], ["person", "now"], value=len(words),
                        text=sum(len(w["text"] or "") for w in words)))
    items = Items(db)
    for i in await items.find(("aim", "step", "experiment"), open_only=True,
                              where="review_at IS NOT NULL AND review_at <= ?", args=(f"{today}",), limit=200):
        if i["owner"] in CORE:
            out.append(Task(i["owner"], f"{i['form']}_due", f"{i['title'][:80]} har nått sin översynsdag {i['review_at'][:10]}",
                            [f"#{'S' if i['form'] == 'aim' else 'T' if i['form'] == 'step' else 'E'}{i['id']}"], due=i["review_at"][:10]))
    for r in await db.fetchall("SELECT research_id, count(*) AS n, sum(findings) AS f FROM research_runs WHERE created_at > ? GROUP BY research_id",
                               (since["researcher"],)):
        out.append(Task("researcher", "mission", f"{r['research_id']}: {r['n']} sökningar, {r['f'] or 0} nya fynd sedan förra planen",
                        views=[f"map:{r['research_id']}"], value=r["f"] or 0))
    decided = await db.fetchone("SELECT count(*) AS n FROM decisions WHERE module LIKE 'dispatcher%' AND created_at > ?", (since["manager"],))
    if decided["n"]:
        out.append(Task("manager", "desk_review", f"desken har fattat {decided['n']} beslut sedan Managers förra körning",
                        views=["policy"], value=decided["n"], text=decided["n"] * 220))
    talk = await db.fetchone("SELECT count(*) AS n, coalesce(sum(length(text)), 0) AS c FROM messages WHERE created_at > ?", (since["assistant"],))
    if talk["n"]:
        out.append(Task("assistant", "conversation", f"{talk['n']} meddelanden i samtalet sedan Assistants förra natt",
                        views=["assistant"], value=talk["n"], text=min(talk["c"], 12_000)))
    return out


async def _neighbours(db: Database, refs: list[str]) -> set[int]:
    """The records a task is about and their neighbours: parent, children and links."""
    ids = {int(n) for r in refs for f, n in REF.findall(str(r)) if f in "STUEOQJ"}
    out = set(ids)
    for i in ids:
        row = await db.fetchone("SELECT parent_id FROM items WHERE id = ?", (i,))
        if row and row["parent_id"]:
            out.add(row["parent_id"])
        out |= {r["id"] for r in await db.fetchall("SELECT id FROM items WHERE parent_id = ? LIMIT 30", (i,))}
        out |= {r["o"] for r in await db.fetchall("SELECT CASE WHEN from_id = ? THEN to_id ELSE from_id END AS o FROM item_links "
                                                    "WHERE from_id = ? OR to_id = ?", (i, i, i))}
    return out


async def _size(db: Database, ids: set[int]) -> int:
    if not ids:
        return 0
    r = await db.fetchone(f"SELECT coalesce(sum(length(title) + length(coalesce(data, '')) + 60), 0) AS n FROM items "
                          f"WHERE id IN ({','.join('?' * len(ids))})", tuple(ids))
    return r["n"]


def _view_size(memory: Path | None, view: str) -> int:
    if memory is None:
        return 0
    files = {"person": "person.md", "now": "now.md", "policy": "policy.md", "assistant": "assistant/working_memory.md"}
    path = memory / (f"research/maps/{view[4:]}.md" if view.startswith("map:") else files.get(view, ""))
    return len(path.read_text()) if path.is_file() else 0


def _core(role: str) -> int:
    return sum(len((PROMPTS / f).read_text()) for f in CORE[role] if (PROMPTS / f).is_file())


async def plan(db: Database, memory: Path | None = None, tasks: list[Task] | None = None, budget: int = BUDGET) -> list[dict]:
    """The runs the queue would make: per role, its tasks in order, as many as fit the budget each."""
    tasks = tasks if tasks is not None else await gather(db)
    runs: list[dict] = []
    for role in CORE:
        mine = sorted((t for t in tasks if t.role == role), key=Task.key)
        run, seen, views, used = None, set(), set(), 0
        for t in mine:
            ids = await _neighbours(db, t.refs) - seen
            cost = await _size(db, ids) + sum(_view_size(memory, v) for v in t.views if v not in views) + t.text
            if run is None or (used + cost > budget and run["tasks"]):
                run = {"role": role, "tasks": [], "core": _core(role), "context": 0}
                runs.append(run)
                seen, views, used = set(), set(), 0
                ids = await _neighbours(db, t.refs)
                cost = await _size(db, ids) + sum(_view_size(memory, v) for v in t.views) + t.text
            run["tasks"].append({"kind": t.kind, "why": t.why[:120], "refs": t.refs[:6], "due": t.due, "point": t.point})
            seen |= ids
            views |= set(t.views)
            used += cost
            run["context"] = used
    return runs


async def shadow(db: Database, memory: Path | None = None, now: datetime | None = None) -> dict:
    """The night's shadow, at its start: what the queue would run tonight. `actual` adds what the roles read."""
    now = now or datetime.now(UTC)
    runs = await plan(db, memory)
    out = {"at": now.isoformat(timespec="minutes"), "runs": runs, "actual": {}}
    history = await db.kv_get(SHADOW_KEY) or []
    history = [h for h in history if h.get("at", "")[:10] != out["at"][:10]][-20:] + [out]
    await db.kv_set(SHADOW_KEY, history)
    log.info("queue (shadow): %d run(s), %d task(s)", len(runs), sum(len(r["tasks"]) for r in runs))
    return out


async def actual(db: Database) -> None:
    """At the night's end: what the roles read and cost in their runs since the shadow was built."""
    history = await db.kv_get(SHADOW_KEY) or []
    if not history:
        return
    since = datetime.fromisoformat(history[-1]["at"]).astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")
    for role, kind in RUN_KIND.items():
        r = await db.fetchone("SELECT count(*) AS runs, sum(length(prompt)) AS n, sum(context_tokens) AS tokens, sum(cost_usd) AS cost "
                              "FROM claude_runs WHERE kind = ? AND created_at >= ?", (kind, since))
        if r["runs"]:
            history[-1]["actual"][role] = {"prompt": r["n"], "tokens": r["tokens"], "cost": r["cost"]}
    await db.kv_set(SHADOW_KEY, history)


def words(s: dict) -> str:
    lines = [f"Kön i skugga {s['at'][:16]}: {len(s['runs'])} körningar, {sum(len(r['tasks']) for r in s['runs'])} uppgifter."]
    for role in CORE:
        mine = [r for r in s["runs"] if r["role"] == role]
        a = s["actual"].get(role)
        did = f"i natt läste {RUN_KIND[role]} {a['prompt']:,} tecken" if a and a.get("prompt") else "ingen körning i natt"
        if not mine:
            lines.append(f"- {role}: inga uppgifter, skulle inte köras ({did}).")
            continue
        n = sum(len(r["tasks"]) for r in mine)
        chars = sum(r["core"] + r["context"] for r in mine)
        kinds: dict[str, int] = {}
        for r in mine:
            for t in r["tasks"]:
                kinds[t["kind"]] = kinds.get(t["kind"], 0) + 1
        lines.append(f"- {role}: {n} uppgifter i {len(mine)} körning(ar), {chars:,} tecken ({did}). "
                     + ", ".join(f"{k} {v}" for k, v in sorted(kinds.items(), key=lambda x: -x[1])))
    return "\n".join(lines)


async def _main(show: bool) -> None:
    from agent.config import load_settings

    s = load_settings()
    db = Database(s.database)
    await db.open()
    try:
        if show:
            for h in (await db.kv_get(SHADOW_KEY) or [])[-7:]:
                print(words(h) + "\n")
        else:
            print(words({"at": datetime.now(UTC).isoformat(timespec="minutes"), "runs": await plan(db, s.workspace / "memory"), "actual": {}}))
    finally:
        await db.close()


if __name__ == "__main__":   # ./deploy/audax queue [now] [friend]: the shadow's last nights, or what it would run now
    import asyncio
    import sys

    asyncio.run(_main(len(sys.argv) < 2 or sys.argv[1] != "now"))
