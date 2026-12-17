"""Where the points to decide come from (agent/docket.py, instance/granskning/2026-11-12-omgang-16-kunskapen.md).

The code raises a point where something happens that a role must take a stand on. All general:

- failing: a watched entry can't be read (raised and resolved by agent/watching.py).
- aging: the owner's own words changed while a role has work that acts on their behalf (missions, watches, rules,
  goals, experiments) or its own interpretations of them in the same part of their life: a judgement is as old as
  what it was judged against (omgång 14), and that holds for the office's own work and conclusions too. One open
  point per role gathers every change until it is answered, with the changed words beside the work and the
  interpretations, so it can't flood and doesn't hang on words matching (a query for "cybersecurity" is not found by
  a search for "säkerhet"; an inferred interest in security stood a week after the owner said it wasn't theirs).
- stale: an open item's next step names something that has closed, or a day that has passed (a goal's next step
  still read "shared before 1 Nov, see #E133" two weeks after the experiment was dropped, in six kinds of prompt).
- lesson: something was closed (an experiment decided, a goal ended, a watch or a rule struck, a request ended).
  What was learned is asked for while it is fresh; the answer becomes a lesson (agent/lessons.py) or "nothing new".
- oversized: a field has grown past its form's size, history kept in what should say where it stands. The role
  writes where it stands; the old text is kept in the item's history.
- planless: an active goal or project, or a pursuit the owner goes for with a last day ahead, has no plan: what reaching it takes isn't written (its `takes`), nothing is
  under way beneath it, or something it takes is unknown with nothing under way to find out. What it takes and what
  comes next is the role's to work out (omgång 18); an answer that says it's handled is held to those three.
- timing: an aim with a plan whose first step comes after something it takes must start (its 'före' less how long it
  takes to prepare). Each such line is judged on its own, and asked about twice at most: when the plan is made, and
  when the day to start comes. A 'före' that has passed or closed is stale's; one without a date isn't counted yet.
"""

from __future__ import annotations

import json
import re
from datetime import date, timedelta

from agent import docket
from agent.db import Database
from agent.forms import FORMS, ROLES, Need, oversized, takes
from agent.items import Items, mentions, ref

# What acts on the owner's behalf, per role, and so can be overtaken by their words.
ACTING = {
    "researcher": ("routine", "rule", "wanted"),
    "director": ("aim", "rule"),
    "manager": ("routine", "rule", "experiment"),
}
AIM_KINDS = ("goal", "project")      # an aim that acts: a pursuit or an idea is the owner's own to move
GOING_FOR = ("interested", "preparing")   # a pursuit the owner said they go for, not yet sent


def planned(aim: dict, today: date) -> bool:
    """An aim the office plans for: an active goal or project, and a pursuit the owner goes for with a last day ahead.
    The pursuit stays the owner's to do; its plan is what the office does to have them ready in time (17 Dec: an
    application the owner meant to send was missed with no step and no word on its last day, and two more stood
    without a date; the office's own lesson said a dated step should exist)."""
    if aim["kind"] in AIM_KINDS:
        return aim["status"] == "active"
    return (aim["kind"] == "pursuit" and aim["status"] in GOING_FOR and bool(aim.get("deadline"))
            and str(aim["deadline"]) >= today.isoformat())


async def _planned(db: Database, today: date) -> list[dict]:
    found = (await Items(db).find("aim", kind=AIM_KINDS, status="active", limit=200)
             + await Items(db).find("aim", kind="pursuit", status=GOING_FOR, limit=200))
    return [a for a in found if planned(a, today)]
# The parts of the owner's life that bear on each other: words in one weigh on interpretations in the others.
AREA_GROUPS = (("interests", "not_interested", "opportunities"), ("communication", "interrupt", "schedule", "limits", "name"),
               ("school",), ("who", "compensate", "social"), ("other",))
CLOSING = ("experiment", "aim", "routine", "rule", "wanted")   # forms whose ending holds a lesson
AGING_CAP = 4000
REVIEWED = ("assistant", "director", "researcher", "manager")   # the roles whose runs hold the points
WORDS_KEEPER = "assistant"   # keeps what the owner said: a newer word that replaces an older one is its to mark


def owner_of(item: dict) -> str:
    """The role a point about an item goes to: its owner, or Director for what no role owns."""
    return item["owner"] if item.get("owner") in REVIEWED else "director"


def _group(area: str | None) -> tuple[str, ...]:
    return next((g for g in AREA_GROUPS if (area or "other") in g), ("other",))
NEW_OVERSIZED = 5                    # oversized points raised at a time, so a first sweep doesn't bury the rest


# --- aging ----------------------------------------------------------------------------------

def _work_line(item: dict) -> str:
    line = Items.line(item)
    if item["form"] == "routine":
        try:
            mission = json.loads(item.get("config") or "{}").get("mission") or {}
        except ValueError:
            mission = {}
        if qs := mission.get("queries"):
            line += " · frågor: " + " | ".join(str(q)[:60] for q in qs[:10]) + (f" (+{len(qs) - 10})" if len(qs) > 10 else "")
    return line


async def work(db: Database, role: str) -> list[dict]:
    """The role's open work that acts on the owner's behalf."""
    out = []
    for form in ACTING.get(role, ()):
        rows = await Items(db).find(form, open_only=True, owner=role, order="updated_at DESC", limit=60)
        out += [r for r in rows if form != "aim" or r["kind"] in AIM_KINDS]
    return out


async def interpretations(db: Database, role: str, areas: set[str]) -> list[dict]:
    """The role's own current conclusions and assumptions about the owner in these areas (not their words)."""
    rows = await Items(db).find("belief", status="current", limit=500,
                                where="json_extract(source, '$.type') != 'owner' AND kind != 'practice'")
    return [b for b in rows if owner_of(b) == role and (b.get("area") or "other") in areas]


async def older_words(db: Database, changed: list[dict], areas: set[str]) -> list[dict]:
    """The owner's own current words in these areas, older than the newest change: what a new word may replace. The
    same area as a change first (a new rule about contact beside the old one), then the rest of the group."""
    newest = max(b["created_at"] for b in changed)
    exact = {b.get("area") or "other" for b in changed}
    rows = await Items(db).find("belief", status="current", limit=500, order="created_at DESC",
                                where="json_extract(source, '$.type') = 'owner' AND kind != 'practice' AND created_at < ?", args=(newest,))
    rows = [b for b in rows if (b.get("area") or "other") in areas and b["id"] not in {x["id"] for x in changed}]
    return sorted(rows, key=lambda b: (b.get("area") or "other") not in exact)


async def owner_words_changed(db: Database, item: dict, force: bool = False) -> None:
    """Items watcher: a belief from the owner was made, or changed status (replaced, withdrawn)."""
    if item["form"] != "belief" or (item.get("source") or {}).get("type") != "owner" or item["kind"] == "practice":
        return
    last = await db.fetchone("SELECT status, changes FROM item_log WHERE item_id = ? ORDER BY id DESC LIMIT 1", (item["id"],))
    created = bool(last and last["changes"] and '"created"' in last["changes"])
    if not (force or created or (last and last["status"])):
        return   # an observation added, a field corrected: the words are the same
    for role in REVIEWED:
        open_row = await db.fetchone("SELECT refs FROM docket WHERE role = ? AND key = 'aging' AND status = 'open'", (role,))
        ids = json.loads(open_row["refs"]) if open_row else []
        if ref(item) not in ids:
            ids.append(ref(item))
        beliefs = [b for b in [await Items(db).get(int(i[2:])) for i in ids] if b]
        beliefs.sort(key=lambda b: b["updated_at"], reverse=True)   # the latest words first: they weigh most
        areas = {a for b in beliefs for a in _group(b.get("area"))}
        mine = await work(db, role)
        theirs = [b for b in await interpretations(db, role, areas) if b["id"] not in {x["id"] for x in beliefs}]
        older = await older_words(db, beliefs, areas) if role == WORDS_KEEPER else []
        if not mine and not theirs and not older:
            continue
        words = "\n".join(f"- {ref(b)} {b['title'][:160]}" + ("" if b["status"] == "current" else f" ({b['status']})") for b in beliefs)
        parts, n = [_fit(f"Ägarens ord som ändrats:\n{words}", 1500)], 1   # the reference; what may be touched is numbered
        sections = [
            (older, "Ägarens äldre ord om samma del av livet (does a newer word replace one of these? Then supersede the old "
                    "one: update its status to superseded and link new → old 'supersedes'. Both standing means both bind, "
                    "and they may say opposite things)", lambda b: f"{ref(b)} {b['title'][:160]} ({b['created_at'][:10]})", 1500),
            (theirs, "Dina egna tolkningar och antaganden om samma del av ägarens liv (does each still hold beside the owner's "
                     "words? Revise, supersede or retract what they contradict)", Items.line, 1200),
            (mine, "Ditt arbete som gör något för ägaren (does any of it still search, watch, filter or aim for what they no "
                   "longer want, or miss what they now want?)", _work_line, 1700)]
        for rows, head, show, cap in sections:
            if rows:
                parts.append(_fit(f"{head}:\n" + "\n".join(docket.numbered([show(b) for b in rows], n)), cap))
                n += len(rows)
        basis = "\n\n".join(parts) + ("\nRead each numbered line against the owner's words above. Change what is touched "
                                       "and answer 'changed' with its numbers in `off`, or 'nothing' with off [] if none is.")
        await docket.raise_point(db, role, "aging", "aging", f"Ägarens ord har ändrats ({len(beliefs)}): berörs ditt arbete eller dina tolkningar?",
                                 basis, ids, weight=2, cap=AGING_CAP + 200)


def _fit(text: str, cap: int) -> str:
    if len(text) <= cap:
        return text
    cut = text[:cap].rsplit("\n", 1)[0]
    return cut + f"\n…({text.count(chr(10)) - cut.count(chr(10))} rader till: find)"


async def seed_aging(db: Database, days: int = 7) -> int:
    """Once, when the points begin: the owner's words of the last days are set beside the work written before them, as
    the shown-once review of omgång 15 let them slide by unanswered."""
    since = f"-{days} days"   # made, or changed status, then: not merely touched (a migration touched them all)
    rows = await Items(db).find("belief", where="json_extract(source, '$.type') = 'owner' AND kind != 'practice' AND id IN "
                                "(SELECT item_id FROM item_log WHERE status IS NOT NULL AND created_at >= datetime('now', ?))",
                                args=(since,), order="id", limit=500)
    for b in rows:
        await owner_words_changed(db, b, force=True)
    return len(rows)


# --- lessons --------------------------------------------------------------------------------

LESSON_FIELDS = ("hypothesis", "intervention", "measure", "outcome", "decision", "why", "about", "what", "ends_when", "condition",
                 "reason", "hits", "asked", "interpretation", "post_mortem", "health")


async def closed(db: Database, item: dict) -> None:
    """Items watcher: something ended. Its owner says what was learned."""
    form = FORMS[item["form"]]
    if item["form"] not in CLOSING or item["status"] not in form.closed or item["owner"] not in ROLES:
        return
    role = owner_of(item)
    if item["form"] == "aim" and item["kind"] not in (*AIM_KINDS, "idea", "pursuit"):
        return
    last = await db.fetchone("SELECT status, note, changes FROM item_log WHERE item_id = ? ORDER BY id DESC LIMIT 1", (item["id"],))
    if not last or last["status"] != item["status"] or (last["changes"] and '"created"' in last["changes"]):
        return   # not the moment it closed
    facts = [f"{k}: {str(item[k])[:300]}" for k in LESSON_FIELDS if item.get(k) not in (None, "")]
    basis = "\n".join([Items.line(item), *facts] + ([f"Varför det avslutades: {last['note']}"] if last["note"] else []))
    basis += ("\nWhat does this teach about how to work (not about the owner: that is a belief)? Answer with decision "
              "'lesson' and the lesson in one or two sentences, general enough to use next time; or 'nothing' if it "
              "teaches nothing new.")
    await docket.raise_point(db, role, f"lesson:{item['id']}", "lesson", f"Vad lärde vi oss av {ref(item)} {item['title'][:80]}?",
                             basis, [ref(item)], weight=1)


async def resolved_problems(db: Database) -> int:
    """A fault the chat reported and the maintainer marked fixed: what did the office learn from it? Manager's, who owns
    how the office works. Once per fault."""
    rows = await db.fetchall("SELECT id, description, resolved_at FROM problems WHERE resolved_at IS NOT NULL "
                             "AND resolved_at >= datetime('now', '-7 days')")
    n = 0
    for r in rows:
        key = f"lesson:problem:{r['id']}"
        if await db.fetchone("SELECT 1 FROM docket WHERE key = ?", (key,)):
            continue
        await docket.raise_point(
            db, "manager", key, "lesson", f"Vad lärde vi oss av felet som rapporterades (#{r['id']})?",
            f"Rapporterat: {r['description'][:600]}\nMarkerat löst {r['resolved_at'][:10]}.\nIs there something in how the office "
            "works that let it happen, and that a lesson would change? Answer 'lesson' with it, or 'nothing' if it was a "
            "fault in the engine only (that is the maintainer's).", weight=1)
        n += 1
    return n


# --- oversized ------------------------------------------------------------------------------

async def sweep_oversized(db: Database, role: str) -> int:
    """Before a role's run: its open items with fields past their size become points, a few at a time."""
    raised = 0
    have = {r["key"] for r in await db.fetchall("SELECT key FROM docket WHERE role = ? AND kind = 'oversized' AND status = 'open'", (role,))}
    for form in FORMS:
        if raised + len(have) >= NEW_OVERSIZED:
            break
        for item in await Items(db).find(form, open_only=True, owner=role, limit=500):
            over = oversized(item)
            key = f"oversized:{item['id']}"
            if not over or key in have:
                continue
            fields = ", ".join(f"{name} {n} tecken (gräns {limit})" for name, n, limit in over)
            await docket.raise_point(
                db, role, key, "oversized", f"Skriv om {ref(item)} {item['title'][:70]} till hur det står nu",
                f"{fields}.\nRead it, write each field as where things stand now (update), and put what happened on the way "
                "in the note: the old text is kept in the history. Then answer 'changed'.", [ref(item)])
            raised += 1
            if raised + len(have) >= NEW_OVERSIZED:
                break
    return raised


# --- stale next steps ------------------------------------------------------------------------

FORWARD = ("next_step", "after", "done_when", "takes")   # the fields that say what comes next; `takes` line by line
STALE_FORMS = ("aim", "step", "experiment", "question", "wanted")
NEW_STALE = 5
MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "maj": 5, "may": 5, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "okt": 10, "oct": 10,
          "nov": 11, "dec": 12}
DAY = re.compile(r"\b(20\d\d)-(\d\d)-(\d\d)\b|\b(\d{1,2})(?:\s?[–-]\s?(\d{1,2}))?\s(jan|feb|mar|apr|maj|may|jun|jul|aug|sep|okt|oct|nov|dec)[a-z]*\b", re.I)


def days_in(text: str, today: date) -> list[date]:
    """The days a text names ('2026-11-01', '1 nov', '17–18 nov': the last of a span), in the year that puts them
    nearest today."""
    out = []
    for m in DAY.finditer(text or ""):
        try:
            if m.group(1):
                out.append(date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
                continue
            month, day = MONTHS[m.group(6).lower()[:3]], int(m.group(5) or m.group(4))
            d = date(today.year, month, day)
            if (d - today).days > 183:
                d = d.replace(year=today.year - 1)
            elif (today - d).days > 183:
                d = d.replace(year=today.year + 1)
            out.append(d)
        except ValueError:
            continue
    return out


async def passed_in(db: Database, item: dict, today: date) -> tuple[list[str], list[str]]:
    """What an item's next step names that has passed: (signature, lines in words). What an aim takes is read line
    by line, for each line points forward on its own."""
    sig, lines = [], []
    for field in FORWARD:
        for text in (item.get(field) or "").splitlines() if field == "takes" else [item.get(field)]:
            if text:
                await _passed(db, text, today, sig, lines)
    return sig, lines


async def _passed(db: Database, text: str, today: date, sig: list[str], lines: list[str]) -> None:
    """What one text names that has closed or passed, added to sig and lines."""
    for form, n in sorted(mentions(text)):
        other = await Items(db).get(n)
        if other and other["form"] == form and other["status"] in FORMS[form].closed:
            sig.append(ref(other))
            lines.append(f"{ref(other)} är {other['status']}: {other['title'][:90]}")
    days = sorted(set(days_in(text, today)))
    if days and max(days) < today:   # every day it names has passed (one still ahead: the step still points forward)
        sig.append(max(days).isoformat())
        lines.append(f"{max(days):%-d %b} har passerat, och inget datum framåt")


async def sweep_stale(db: Database, role: str, today: date | None = None) -> int:
    """Before a role's run: its open items whose next step names what has closed or passed become points, once per
    such state (answered 'kept', the same state isn't asked again; a new closed thing or day is)."""
    today = today or date.today()
    raised = 0
    for form in STALE_FORMS:
        for item in await Items(db).find(form, open_only=True, limit=500):
            if owner_of(item) != role:
                continue
            key = f"stale:{item['id']}"
            sig, lines = await passed_in(db, item, today)
            if not sig:
                await docket.resolve(db, key, "nästa steg är aktuellt nu", role)
                continue
            sig = sorted(set(sig))
            if await db.fetchone("SELECT 1 FROM docket WHERE key = ? AND status = 'answered' AND refs = ?", (key, json.dumps(sig))):
                continue
            if not await db.fetchone("SELECT 1 FROM docket WHERE key = ? AND status = 'open'", (key,)) and raised >= NEW_STALE:
                continue
            fields = "\n".join(f"{f}: {item[f]}" for f in FORWARD if item.get(f))
            await docket.raise_point(
                db, role, key, "stale", f"Nästa steg i {ref(item)} {item['title'][:70]} hänvisar till det som passerat",
                f"{fields}\n\n" + "\n".join(f"- {x}" for x in lines) + "\nWrite each field as it stands now (update, with a note; "
                "the old text is kept in the history) and answer 'changed', or answer 'kept' if it holds as written.", sig)
            raised += 1
    return raised


# --- what the owner goes for, without a plan ---------------------------------------------------

OPEN_WORK = ("planned", "doing", "waiting", "running", "evaluating")   # a step or an experiment still under way
NEW_PLANLESS = 3
PLAN_QUIET = 30   # days a 'kept' stands while nothing under the aim changes


async def _under(db: Database, aim_id: int) -> list[dict]:
    """Everything under an aim, and under the aims under it."""
    out, todo, seen = [], [aim_id], set()
    while todo:
        pid = todo.pop()
        if pid in seen:
            continue
        seen.add(pid)
        for child in await Items(db).find(parent=pid, limit=500):
            out.append(child)
            if child["form"] == "aim":
                todo.append(child["id"])
    return out


def _dated(item: dict) -> str:
    return Items.line(item) + "".join(f" · {k} {item[k]}" for k in ("deadline", "remind_at", "next_step") if item.get(k))


FINDS_OUT = ("ask_owner", "check", "research")   # the steps that settle what isn't known


def plan_gaps(aim: dict, under: list[dict]) -> list[str]:
    """What an active goal or project lacks of a plan, in words the role can act on; empty when it has one. A plan is
    what reaching it takes, written so each thing can be counted back from (`takes`), and something under way."""
    gaps = []
    try:
        needs = takes(aim.get("takes"))
    except ValueError as e:   # written before the form held it
        needs, gaps = [], [f"its `takes` doesn't read as the form says: {e}"]
    moving = [i for i in under if i["form"] in ("step", "experiment") and i["status"] in OPEN_WORK]
    if not needs and not gaps:
        gaps.append("what reaching it takes isn't written: set its `takes`, one line per thing to make, gather or learn "
                    "first, how long it takes to prepare, whether the owner has it, and what it must be ready before")
    if not moving:
        gaps.append("nothing under it is under way: no open step or experiment")
    if (unknown := [n.what for n in needs if n.has == "okänt"]) and not any(i.get("action") in FINDS_OUT for i in moving):
        gaps.append(f"what isn't known ({', '.join(unknown)}) has no open step that asks or finds out")
    return gaps


async def sweep_planless(db: Database, role: str, today: date | None = None) -> int:
    """Before a role's run: an active goal or project without a plan becomes a point. The review showed what had
    passed or stalled, never what was missing (9 Dec: an owner's internship, income and residency aims had stood a
    month with no step and empty notes, while the finding that said an application needs a portfolio a month ahead
    went only to timing; 10 Dec: answered with one step each, and the portfolio named in the point never came up).
    The code sees what is missing; what it takes and what comes next is the role's judgement. Answered 'kept', it is
    not asked again while nothing under the aim changes."""
    today = today or date.today()
    raised = 0
    for aim in await _planned(db, today):
        if owner_of(aim) != role:
            continue
        key = f"plan:{aim['id']}"
        under = await _under(db, aim["id"])
        if not (gaps := plan_gaps(aim, under)):
            await docket.resolve(db, key, "planen finns och något är på gång", role)
            continue
        ahead = [i for i in under if i["form"] == "aim" and i["status"] not in FORMS["aim"].closed]
        sig = sorted({ref(i) for i in ahead} | ({str(aim["deadline"])} if aim.get("deadline") else set()))
        if await db.fetchone("SELECT 1 FROM docket WHERE key = ? AND status = 'answered' AND decision IN ('kept', 'nothing') "
                             "AND refs = ? AND answered_at >= datetime('now', ?)", (key, json.dumps(sig), f"-{PLAN_QUIET} days")):
            continue
        if not await db.fetchone("SELECT 1 FROM docket WHERE key = ? AND status = 'open'", (key,)) and raised >= NEW_PLANLESS:
            continue
        done = [i for i in under if i["form"] == "step" and i["status"] == "done"]
        done.sort(key=lambda i: i.get("updated_at") or "", reverse=True)
        moving = [i for i in under if i["form"] in ("step", "experiment") and i["status"] in OPEN_WORK]
        parts = [_dated(aim)]
        parts.append(
            "Missing: " + "; ".join(gaps) + ".\nMake its plan. First what reaching it takes: what has to be made, gathered "
            "or learned before (an application's material, a skill, a document, a contact), how long each takes to "
            "prepare, whether the owner has it (the profile; 'okänt' if it isn't known), and what it must be ready before "
            "(the dates and opportunities below). That is its `takes` (update). Then, counting back from those dates, the "
            "steps under it, each with an owner, a date and what counts as done, and one that asks or finds out what is "
            "unknown; keep next_step to the nearest. If it is the owner's own pursuit, the owner does it: the plan is what the "
            "office does so they are ready in time (find out what is unknown, a word in good time, one on the last day if it "
            "isn't sent), never work handed to them. Work inside the office (research, check, decide) asks nothing of the "
            "owner, so a quiet owner is no reason to wait. Then answer 'changed': it is checked against the three. If it "
            "needs no plan now (something the owner keeps to themselves, or rests by their own word), answer 'kept' with "
            "why: it isn't asked again while nothing under it changes.")   # first: what follows is what a cap may cut
        parts += [f"{k}: {aim[k]}" for k in ("why", "about") if aim.get(k)]
        if aim.get("takes"):
            parts.append("takes:\n" + aim["takes"])
        if ahead:
            parts.append("Open under it:\n" + "\n".join(f"- {_dated(i)}" for i in ahead))
        if moving:
            parts.append("Under way:\n" + "\n".join(f"- {Items.line(i)}" for i in moving))
        if done:
            parts.append("Done under it, latest first:\n" + "\n".join(
                f"- {Items.line(i)}" + (f" · {i['result'][:160]}" if i.get("result") else "") for i in done[:3]))
        await docket.raise_point(db, role, key, "planless", f"{ref(aim)} {aim['title'][:70]}: "
                                 + ("inget är på gång" if any(g.startswith("nothing") for g in gaps) else "planen saknar delar"),
                                 "\n\n".join(parts), sig, due=aim.get("deadline"), persists=True)
        raised += 1
    return raised


# --- what an aim takes, against its dates (omgång 18, C) ----------------------------------------

DATED = {"aim": ("deadline",), "opportunity": ("deadline", "date"), "step": ("review_at",), "experiment": ("review_at",)}


async def day_of(db: Database, before: str | None) -> date | None:
    """The day a line's 'före' falls on: a date as written, or the date of the item it names (an aim's deadline, or
    its opportunity's; an opportunity's deadline or day; a step's day). None when it names nothing dated, or
    something closed (that is stale's)."""
    if not before:
        return None
    if not before.startswith("#"):
        return date.fromisoformat(before)
    [(form, n)] = mentions(before) or [(None, 0)]
    item = await Items(db).get(n) if n else None
    if not item or item["form"] != form or item["status"] in FORMS[form].closed:
        return None
    if form == "aim" and not item.get("deadline") and item.get("opportunity"):
        item = await Items(db).get(int(item["opportunity"])) or item
    for k in DATED.get(item["form"], ()):
        if item.get(k):
            return date.fromisoformat(str(item[k])[:10])
    return None


async def counted(db: Database, aim: dict) -> list[tuple[Need, date | None, date | None]]:
    """What an aim takes, each with the day it must be ready by and the day to start (that day less how long it takes
    to prepare); None where it isn't dated."""
    try:
        needs = takes(aim.get("takes"))
    except ValueError:
        return []
    out = []
    for n in needs:
        by = await day_of(db, n.before)
        out.append((n, by, by - timedelta(days=n.days) if by else None))
    return out


async def late(db: Database, aim: dict, under: list[dict], today: date) -> list[tuple[str, str, date]]:
    """The lines of an aim's plan that nothing under it reaches in time: (signature, line in words, day to start). A
    line the owner has, or whose 'före' isn't dated or has passed, isn't counted. 'In time' is by dates alone: the
    first step under way comes no later than the day to start, or tomorrow when that day has come; whether it is the
    right step is the role's to judge."""
    days = [date.fromisoformat(str(i["review_at"])[:10]) for i in under
            if i["form"] in ("step", "experiment") and i["status"] in OPEN_WORK and i.get("review_at")]
    first = min(days) if days else None
    out = []
    for n, by, start in await counted(db, aim):
        # nothing planned now happens before tomorrow: a role plans at night, and a step is a day (12 Dec: a role made
        # the step for the next morning, the earliest it could, and was refused, for the day to start was that evening)
        if n.has == "ja" or by is None or by < today or (first and first <= max(start, today + timedelta(days=1))):
            continue
        phase = "start" if start <= today else "plan"   # asked when the plan is made, and once more when the day comes
        out.append((f"{n.what} · {start} · {phase}",
                    f"{n.line()} → klart {by}, börja senast {start}" + (" (i dag eller passerat)" if phase == "start" else "")
                    + (f"; första steget under målet: {first}" if first else "; inget steg under målet har ett datum"), start))
    return out


async def sweep_timing(db: Database, role: str, today: date | None = None) -> int:
    """Before a role's run: an aim with a plan whose first step comes after something it takes must start becomes a
    point, one numbered line per such thing (11 Dec: a CV due the next day, and the step that asks about it two days
    later). A line judged to hold isn't asked again until its day to start comes, or the line changes."""
    today = today or date.today()
    raised = 0
    aims = [a for a in await _planned(db, today) if a.get("takes")]
    for aim in aims:
        if owner_of(aim) != role:
            continue
        key = f"time:{aim['id']}"
        under = await _under(db, aim["id"])
        held = set()
        for p in await db.fetchall("SELECT * FROM docket WHERE key = ? AND status = 'answered'", (key,)):
            held.update(docket.held_lines(dict(p)))
        lines = [x for x in (await late(db, aim, under, today) if not plan_gaps(aim, under) else []) if x[0] not in held]
        if not lines:
            await docket.resolve(db, key, "det som krävs hinns med", role)
            continue
        steps = sorted((i for i in under if i["form"] in ("step", "experiment") and i["status"] in OPEN_WORK),
                       key=lambda i: str(i.get("review_at") or ""))
        same, mine = [], {by for _, by, _ in await counted(db, aim) if by}   # the same day elsewhere: prepared once
        for other in aims:
            if other["id"] != aim["id"]:
                for n, by, _ in await counted(db, other):
                    if by in mine and n.has != "ja":
                        same.append(f"- {ref(other)}: {n.line()}")
        basis = [
            _dated(aim),
            "Something it takes must start before anything under it happens. Judge each line on its own: is it under "
            "way after all (say how), or does the plan change: a step under it dated no later than the day to start, or "
            "the line itself (what the owner has, how long it takes, what it is for). Then answer 'changed', naming the "
            "lines you changed in `off`, or 'kept' with [] if every line holds as it is: a line that holds isn't asked "
            "again until its day to start comes.",
            "\n".join(docket.numbered([x[1] for x in lines])),
            "Under way under it:\n" + "\n".join(f"- {_dated(i)} · {i.get('review_at') or ''}" for i in steps),
        ]
        if same:
            basis.append("The same day in other aims' plans:\n" + "\n".join(dict.fromkeys(same)))
        await docket.raise_point(db, role, key, "timing", f"{ref(aim)} {aim['title'][:70]}: det som krävs hinns inte med",
                                 "\n\n".join(basis), [x[0] for x in lines], due=min(x[2] for x in lines).isoformat(),
                                 persists=True)
        raised += 1
    return raised


async def answer_holds(db: Database, point: dict, off: list[int] | None = None) -> str | None:
    """What a point's answer of handled ('done', 'changed', 'struck') claims, held against the items, for the kinds
    where the code can tell; None when it holds or the kind has no check. A timing line named as changed (`off`) must
    reach in time now. A role that answers 'changed' with one step
    for a plan (10 Dec) hears at once what is still missing, in the same run."""
    if point["kind"] == "planless":
        aim = await Items(db).get(int(point["key"].split(":", 1)[1]))
        if aim and planned(aim, date.today()):
            return "; ".join(plan_gaps(aim, await _under(db, aim["id"]))) or None
    if point["kind"] == "timing" and off:
        aim = await Items(db).get(int(point["key"].split(":", 1)[1]))
        if aim and aim["status"] == "active":
            refs = json.loads(point["refs"] or "[]")
            line = lambda sig: sig.rsplit(" · ", 1)[0]   # the line and its day to start, whichever the phase
            named = {line(refs[i - 1]) for i in off if 0 < i <= len(refs)}
            still = [text for sig, text, _ in await late(db, aim, await _under(db, aim["id"]), date.today()) if line(sig) in named]
            if still:
                return "these still don't reach in time: " + " / ".join(still)
    return None


async def resolve_fixed(db: Database, item: dict) -> None:
    """Items watcher: an oversized point clears when its item is within size again, or closed."""
    if oversized(item) and item["status"] not in FORMS[item["form"]].closed:
        return
    await docket.resolve(db, f"oversized:{item['id']}", "inom storleken nu")


WATCHERS = (owner_words_changed, closed, resolve_fixed)
