"""What a role must decide now (instance/granskning/2026-11-12-omgang-16-kunskapen.md, "Att avgöra nu").

The review used to list what a role should look at, and a line could slide by unanswered run after run (11 Nov: an
entry of the company watch returned 404 and a mission searched for what the owner had ruled out; both were shown, and
neither was answered). A point is different: it is one matter, with what is needed to decide it written in, and it
stays until the role answers it with the `answer` tool. An unanswered point comes back, counted; after a few runs
Manager sees it. A point whose matter clears by itself (the address reads again) is resolved by the code.

The code raises points where something happens: a watched entry starts failing (agent/watching.py), the owner's own
words change while the role has work written before them, something is closed and its lesson is due, a field has
grown past its form's size. One matter is one open point (role + key); raising it again updates its basis.
"""

from __future__ import annotations

import json
import re
from datetime import date

from agent.db import Database

SHOWN_TOO_OFTEN = 3      # shown this many runs without an answer: Manager sees it
BUDGET = 9000            # characters of points in one prompt; the rest waits, counted
BASIS_MAX = 2500         # characters of basis per point
DECISIONS = ("done", "changed", "kept", "struck", "nothing", "later", "lesson")
FIXED = ("done", "changed", "struck")   # answers that say the matter was handled: if it persists, it is asked again at once
NUMBER = re.compile(r"^\s*\[(\d+)\] ", re.M)   # a numbered line of a basis: '[3] …'


def numbered(lines: list[str], start: int = 1) -> list[str]:
    """Lines to be judged one by one (12 Nov: a point of ten lines got one 'kept' while one of them said the opposite of
    what it cited). Each gets a number, and the answer names the numbers that do not hold."""
    return [f"[{i}] {x}" for i, x in enumerate(lines, start)]


def numbers_in(basis: str) -> set[int]:
    return {int(n) for n in NUMBER.findall(basis or "")}


async def raise_point(db: Database, role: str, key: str, kind: str, title: str, basis: str = "", refs: list[str] | None = None,
                      due: str | None = None, weight: int = 0, cap: int = BASIS_MAX, quiet_days: int = 0,
                      persists: bool = False) -> int:
    """Opens the point, or updates the open one with the same key. Returns its id, or 0 when the same matter was
    answered within `quiet_days` (a state that persists isn't asked about at every reading). `persists`: the point is
    raised while a state lasts, so one answered as handled that is raised again was not handled, and is asked at once."""
    row = await db.fetchone("SELECT id FROM docket WHERE role = ? AND key = ? AND status = 'open'", (role, key))
    # the last answer, also when the point is open: a state that lasts is raised again at each reading, and the answer
    # beside it must stay (16 Nov: it was written only when the point opened, the next reading wrote the basis anew
    # without it, and the role answered from its memory that the matter was handled, three times)
    last = await db.fetchone(
        "SELECT * FROM docket WHERE role = ? AND key = ? AND status = 'answered' ORDER BY id DESC LIMIT 1", (role, key))
    if persists and last and last["decision"] in FIXED:
        # it was answered as handled, and the matter is still here: asked again at once, with the answer beside it
        # (13 Nov: a failing entry answered 'changed' while the op used could not strike it, and it went on failing)
        basis = (f"Svarat {last['answered_at'][:10]} ({last['decision']}): {last['answer'][:300]}\nMen saken står kvar. "
                 "Look at what was done and why it didn't take.\n\n" + basis)
    elif not row and last and quiet_days and await db.fetchone("SELECT 1 FROM docket WHERE id = ? AND answered_at >= datetime('now', ?)",
                                                   (last["id"], f"-{quiet_days} days")):
        return 0
    basis = _cap(basis, cap)
    if row:
        await db.execute("UPDATE docket SET title = ?, basis = ?, refs = ?, due = ?, weight = max(weight, ?), updated_at = datetime('now') "
                         "WHERE id = ?", (title, basis, json.dumps(refs or []), due, weight, row["id"]))
        return row["id"]
    return await db.insert("docket", role=role, key=key, kind=kind, title=title, basis=basis, refs=json.dumps(refs or []),
                           due=due, weight=weight)


async def resolve(db: Database, key: str, why: str, role: str | None = None) -> int:
    """The matter cleared by itself: the open point is closed, with why."""
    sql, args = "UPDATE docket SET status = 'resolved', answer = ?, answered_at = datetime('now') WHERE key = ? AND status = 'open'", [why, key]
    if role:
        sql += " AND role = ?"; args.append(role)
    return await db.execute_count(sql, tuple(args))


SHOWN = re.compile(r"^D(\d+) \[", re.M)


async def shown_in(db: Database, prompt: str) -> None:
    """A run started with this prompt: the open points in it count as shown once more. Counted here and not when the
    prompt is built, for a prompt can be built and the run held (14 Nov: Manager's run waited for the budget every ten
    minutes through a night, and its points were counted as shown 36 times by a role that had not seen them once)."""
    ids = sorted({int(m) for m in SHOWN.findall(prompt or "")})
    if ids:
        await db.execute(f"UPDATE docket SET shown = shown + 1 WHERE status = 'open' AND id IN ({','.join('?' * len(ids))})", tuple(ids))


async def get(db: Database, point_id: int) -> dict | None:
    row = await db.fetchone("SELECT * FROM docket WHERE id = ?", (point_id,))
    return dict(row) if row else None


async def open_points(db: Database, role: str, today: date | None = None) -> list[dict]:
    """The role's open points, in the order they are to be decided: the ones with a last day first, then by weight."""
    today = today or date.today()
    rows = await db.fetchall("SELECT * FROM docket WHERE role = ? AND status = 'open' AND (later IS NULL OR later <= ?) "
                             "ORDER BY due IS NULL, due, weight DESC, id", (role, today.isoformat()))
    return [dict(r) for r in rows]


def line(p: dict) -> str:
    head = f"D{p['id']} [{p['kind']}] {p['title']}"
    if p["due"]:
        head += f" · senast {p['due']}"
    if p["shown"]:
        head += f" · obesvarad {p['shown']} gång{'er' if p['shown'] > 1 else ''}"
    return head + ("\n" + "\n".join("  " + x for x in p["basis"].splitlines()) if p["basis"] else "")


async def render(db: Database, role: str, today: date | None = None, budget: int = BUDGET) -> str:
    """The points for a role's prompt, within the budget. They count as shown when a run with them starts (shown_in)."""
    points = await open_points(db, role, today)
    if not points:
        return ""
    out, used, shown = [], 0, []
    for p in points:
        text = line(p)
        if out and used + len(text) > budget:
            break
        out.append(text)
        used += len(text)
        shown.append(p["id"])
    rest = len(points) - len(shown)
    head = ("Att avgöra nu (each point needs an answer with the `answer` tool: its id, a decision and a note in Swedish; "
            "decide each on the basis written in, and read more only if you need to. A point with numbered lines [1] … "
            "also needs `off`: judge each line on its own and name the numbers that do not hold, or [] if every one does. "
            "An unanswered point comes back):")
    tail = f"\n({rest} punkt(er) till väntar; de kommer i nästa körning)" if rest else ""
    return head + "\n" + "\n\n".join(out) + tail


async def answer(db: Database, role: str, point_id: int, decision: str, note: str, later: str | None = None,
                 off: list[int] | None = None) -> dict:
    """The role's answer. 'later' needs a day; the point comes back then. A point with numbered lines needs `off`: the
    numbers that do not hold, or none, and the decision must agree with it. An answer that says the matter is handled
    is held against what it claims, where its kind can tell (agent/points.py answer_holds). Returns the point."""
    p = await get(db, point_id)
    if p is None or p["role"] != role:
        raise ValueError(f"D{point_id} is not one of your points")
    if p["status"] != "open":
        raise ValueError(f"D{point_id} is already {p['status']}")
    if decision not in DECISIONS:
        raise ValueError(f"decision must be one of {', '.join(DECISIONS)}")
    if not (note or "").strip():
        raise ValueError("a note is needed: what you decided and why, in Swedish")
    if (numbers := numbers_in(p["basis"])) and decision != "later":
        if off is None:
            raise ValueError(f"D{point_id} has numbered lines: give `off`, the number of each line that does not hold, "
                             "or [] if every one holds. Judge each line on its own")
        off = sorted({int(x) for x in off})
        if wrong := [x for x in off if x not in numbers]:
            raise ValueError(f"D{point_id} has no line {', '.join(map(str, wrong))}")
        if off and decision in ("kept", "nothing"):
            raise ValueError(f"you name {', '.join(map(str, off))} as not holding: change them (or strike them), then "
                             "answer 'changed' or 'struck'")
        if not off and decision in ("changed", "struck"):
            raise ValueError(f"'{decision}' says something did not hold: name its numbers in `off`")
        note = f"Håller inte: {', '.join(map(str, off)) or 'ingen'}. {note.strip()}"
    if decision in FIXED:
        from agent.points import answer_holds   # each kind's own check of what its answer claims (agent/points.py)

        if gap := await answer_holds(db, p, off or []):
            raise ValueError(f"'{decision}' says D{point_id} is handled, but {gap}. Do that, then answer again")
    if decision == "later":
        try:
            day = date.fromisoformat((later or "")[:10])
        except ValueError:
            raise ValueError("'later' needs the day it comes back (YYYY-MM-DD)") from None
        await db.execute("UPDATE docket SET later = ?, answer = ?, shown = 0, updated_at = datetime('now') WHERE id = ?",
                         (day.isoformat(), note.strip(), point_id))
    else:
        await db.execute("UPDATE docket SET status = 'answered', decision = ?, answer = ?, answered_at = datetime('now'), "
                         "updated_at = datetime('now') WHERE id = ?", (decision, note.strip(), point_id))
    return await get(db, point_id)


HELD = re.compile(r"^Håller inte: ([\d, ]+|ingen)\.")   # how answer() writes `off` into the note


def held_lines(point: dict) -> list[str]:
    """Of an answered point with numbered lines, the refs of the lines its answer said hold (refs are in the order of
    the lines). Nothing for a point without numbered lines, or one answered 'later'."""
    m = HELD.match(point.get("answer") or "")
    if not m:
        return []
    off = {int(x) for x in re.findall(r"\d+", m.group(1))}
    return [r for i, r in enumerate(json.loads(point.get("refs") or "[]"), 1) if i not in off]


async def unanswered(db: Database) -> str:
    """For Manager: points other roles have been shown again and again without answering."""
    rows = await db.fetchall("SELECT * FROM docket WHERE status = 'open' AND shown >= ? ORDER BY shown DESC, id", (SHOWN_TOO_OFTEN,))
    if not rows:
        return ""
    return ("Punkter som lämnats obesvarade (the office's own matters sliding by: ask the role with a post, or tell the "
            "maintainer if a point can't be answered):\n"
            + "\n".join(f"- D{r['id']} hos {r['role']}: {r['title'][:120]} · visad {r['shown']} gånger" for r in rows))


async def new_since(db: Database, role: str, since_utc: str) -> int:
    r = await db.fetchone("SELECT count(*) AS n FROM docket WHERE role = ? AND status = 'open' AND created_at > ?", (role, since_utc))
    return r["n"] if r else 0


async def stats(db: Database, days: int = 14) -> dict[str, dict[str, int]]:
    """Per role: raised, answered, resolved by themselves and still open, over the last days."""
    out: dict[str, dict[str, int]] = {}
    for r in await db.fetchall("SELECT role, status, count(*) AS n FROM docket WHERE created_at >= datetime('now', ?) GROUP BY role, status",
                               (f"-{days} days",)):
        out.setdefault(r["role"], {})[r["status"]] = r["n"]
    return out


def _cap(text: str, cap: int = BASIS_MAX) -> str:
    text = (text or "").strip()
    return text if len(text) <= cap else text[:cap].rsplit("\n", 1)[0] + "\n…(read the items for the rest)"

