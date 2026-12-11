"""The calendar and the review (instance/granskning/2026-10-20-omgang-1-grunden.md, "Motorerna"): what is due, who
should be woken for it, and what each role should tidy.

Nothing runs forever: every step, experiment and question has a date it is looked at again (agent/forms.py). When
that date comes, the calendar wakes the role that owns it, or, for a step the Assistant owns that tells or asks the
owner something, has the Assistant do it at once. A question the owner hasn't answered in a week is closed as
unanswered, which is something to understand rather than to ask again. The review lays out, for a role's run, what
is due, what has stalled, what was never judged, and the balance between improving and exploring.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from agent.db import Database
from agent.forms import FORMS
from agent.items import Items, parse_ref, ref

log = logging.getLogger(__name__)

UNANSWERED_AFTER = timedelta(days=7)
STALLED_AFTER = timedelta(days=7)
BELIEF_FRESH = timedelta(days=45)   # a preference, pattern or hypothesis not looked at this long may no longer hold
OWNER_FACING = ("tell_owner", "ask_owner")


def stamp(now: datetime) -> str:
    """How review_at is compared: dates ('2026-10-21') and times ('2026-10-21 12:00') in local time sort together."""
    return f"{now:%Y-%m-%d %H:%M}"


async def due_items(db: Database, now: datetime, role: str | None = None) -> list[dict]:
    """Open items whose date has come."""
    return await Items(db).find(open_only=True, owner=role, where="review_at IS NOT NULL AND review_at <= ?", args=(stamp(now),),
                                order="review_at, id")


def describe(item: dict) -> str:
    extra = []
    for k in ("action", "done_when", "after", "hypothesis", "measure", "to", "why"):
        if item.get(k):
            extra.append(f"{k}: {item[k]}")
    return Items.line(item) + f" · dags {item['review_at']}" + (" · " + " · ".join(extra) if extra else "")


async def answered_since(db: Database, role: str, since: str) -> list[dict]:
    """Questions a role asked that got an answer since its last run: the answer goes back to who asked."""
    return await Items(db).find("question", status=("answered", "unanswered"), owner=role, where="updated_at >= ?", args=(since,))


async def sweeps(db: Database, role: str, now: datetime, memory=None) -> None:
    """Before a role's run: what has grown, passed or drifted from what it cites becomes points (omgång 16)."""
    from agent import freshness, points

    await points.sweep_oversized(db, role)
    await points.sweep_stale(db, role, now.date())
    await points.sweep_planless(db, role, now.date())
    await points.sweep_timing(db, role, now.date())
    if memory is not None:
        await freshness.cite_points(db, memory, role)
    if role == "researcher":
        from agent import search_points

        await search_points.sweep(db, now)


async def review(db: Database, role: str, now: datetime, memory=None) -> str:
    """What a role should look at in its run and tidy in its cleaning pass. Swedish headings, English notes."""
    items = Items(db)
    parts = []
    from agent import docket, points

    await sweeps(db, role, now, memory)
    if decide := await docket.render(db, role, now.date()):   # what must be answered comes first (omgång 16)
        parts.append(decide)
    due = await due_items(db, now, role)
    if due:
        parts.append("Dags nu (due; act on each, or move its date with a reason):\n" + "\n".join(f"- {describe(i)}" for i in due))
    stalled = await items.find("step", status=("doing", "waiting"), owner=role, where="updated_at < datetime('now', ?)",
                               args=(f"-{STALLED_AFTER.days} days",))
    stalled = [s for s in stalled if s not in due]
    if stalled:
        parts.append("Steg som stannat (stalled a week or more):\n" + "\n".join(f"- {describe(i)}" for i in stalled))
    overdue = [e for e in await items.find("experiment", status=("running", "evaluating"), owner=role)
               if e["review_at"] and e["review_at"] < f"{now - timedelta(days=7):%Y-%m-%d}"]
    if overdue:
        parts.append("Experiment långt förbi sitt datum: decide now (kept, adjusted or dropped) on what you have; waiting longer "
                     "rarely brings more data, and an undecided experiment teaches nothing:\n" + "\n".join(f"- {describe(e)}" for e in overdue))
    running = await items.find("experiment", status=("planned", "running", "evaluating"), owner=role)
    if running:
        parts.append("Experiment som pågår:\n" + "\n".join(f"- {describe(i)}" for i in running))
    recent = await items.find("experiment", owner=role, where="created_at >= datetime('now', '-21 days')")
    if role in ("director", "manager", "researcher"):
        n_explore = sum(1 for e in recent if e["kind"] == "explore")
        parts.append(f"Balans senaste tre veckorna: {len(recent) - n_explore} förbättra, {n_explore} utforska.")
    from agent.questions import wondering
    from agent.threads import for_review

    if wonder := await wondering(db, role):
        parts.append(wonder)
    if threads_text := await for_review(db, role, now):
        parts.append(threads_text)
    from agent.assumptions import for_review as assumed

    if assumed_text := await assumed(db, role, now):
        parts.append(assumed_text)
    if role in ("assistant", "director", "manager"):
        old = await items.find("belief", status="current", owner=role, kind=("preference", "pattern", "hypothesis", "value"),
                               where="valid_until IS NULL AND updated_at < datetime('now', ?)", args=(f"-{BELIEF_FRESH.days} days",),
                               order="updated_at", limit=8)
        if old:
            parts.append(f"Uppfattningar som inte setts över på {BELIEF_FRESH.days} dagar (may have changed: does anything since "
                         "confirm or contradict them? Renew, revise or retract; or notice in passing whether they still hold):\n"
                         + "\n".join(f"- {Items.line(i)} · senast {i['updated_at'][:10]}" for i in old))
    expired = await items.find("belief", status="current", owner=role, where="valid_until IS NOT NULL AND valid_until < ?",
                               args=(f"{now:%Y-%m-%d}",))
    if expired:
        parts.append("Uppfattningar som passerat sitt datum (retract or renew):\n" + "\n".join(f"- {Items.line(i)}" for i in expired))
    from agent.posts import Posts

    mine = await Posts(db).standing(sender=role)
    if mine:
        parts.append("Dina order och anvisningar som gäller (still right? `withdraw` one that no longer serves; it ends by itself on its date):\n"
                     + "\n".join(f"- #P{o['id']} ({o['kind']}) till {o['recipient']}, gäller till {o['until'] or '?'}: {o['body'][:300]}" for o in mine))
    under = await Posts(db).standing(recipient=role)
    if under:
        parts.append("Order och anvisningar du arbetar under; only these hold, and only until their date (if one stops your work or seems wrong, "
                     "question it with a post to the sender, and do what it doesn't cover):\n"
                     + "\n".join(f"- #P{o['id']} ({o['kind']}) från {o['sender']}, gäller till {o['until'] or '?'}: {o['body'][:300]}" for o in under))
    if memory is not None:
        from agent.texts import oversized

        if big := oversized(memory, role):
            parts.append("Texter som vuxit förbi sin storlek (tighten: refer by id instead of copying):\n" + "\n".join(f"- {b}" for b in big))
        from agent.freshness import for_review as freshness

        if fresh := await freshness(db, memory, role):
            parts.append(fresh)
    from agent import facit

    if trial := await facit.for_review(db, role):
        parts.append(trial)
    if role == "researcher":   # each weak source and failed test case is a point now (agent/search_points.py)
        from agent.wanted import for_review as wanted_review

        if wanted_text := await wanted_review(db):
            parts.append(wanted_text)
        from agent import cases

        if cases_text := await cases.report(db):
            parts.append(cases_text.split("\n")[0])   # the measure; each failed case is a point
        from agent.crosscheck import mission_drops

        if drops := await mission_drops(db):
            parts.append(drops)
        if not await items.find("experiment", status=("planned", "running", "evaluating"), owner="researcher", limit=1):
            parts.append("Metodförsök: none running. The search is a standing project: start one experiment (#E) aimed at "
                         "its weakest spot in the test cases (a blind spot, a kind of method that brings nothing of "
                         "what mattered), with the test cases as its measure.")
    if role == "manager":
        parts.append(await pulse(db, now))
        if slid := await docket.unanswered(db):
            parts.append(slid)
    if role in ("researcher", "manager"):
        from agent.thoughts import outcomes

        if mine := await outcomes(db, role):
            parts.append(mine)
    rules = await items.find("rule", status="active", owner=role)
    if rules:
        parts.append("Regler (hits = how often each threw something away; one that never hits, or stops a lot, is worth a look):\n"
                     + "\n".join(f"- {Items.line(r)} · hits {r.get('hits') or 0}" for r in rules))
    return "\n\n".join(parts) or "Inget att städa just nu."


LOW_YIELD_AFTER = 20   # findings read before a source's yield says anything
NOISY_SHARE = 1 / 3    # a source keeping less than this part of what the whole intake keeps is noisy (relative, so it holds
                       # for an owner with much passing and one with little)
EXPECTED = 2           # what reached the owner is only compared where the intake's rate expects at least this many,
                       # so a small source isn't flagged by chance
SAMPLE = 8             # recent findings shown per flagged source


async def source_yields(db: Database, days: int = 30) -> list[dict]:
    """Each watched source's last month: in, kept, sent, and a flag when it is weak (instance/granskning/
    2026-11-01-omgang-9-kallor.md: a source bringing 257 and keeping 7 was never flagged, only one keeping nothing)."""
    from agent import routines

    rows = {r["source"]: r for r in await db.fetchall(
        "SELECT e.source, count(DISTINCT e.id) AS n, count(c.id) AS judged, "
        "sum(c.status NOT IN ('dropped', 'expired')) AS kept, sum(c.status IN ('sent', 'pulled')) AS sent "
        "FROM events e LEFT JOIN candidates c ON c.event_id = e.id "
        "WHERE e.source LIKE 'stream:%' AND e.created_at >= datetime('now', ?) GROUP BY e.source", (f"-{days} days",))}
    total_n = sum(r["n"] for r in rows.values())
    overall = sum(r["kept"] or 0 for r in rows.values()) / total_n if total_n else 0.0
    reached = sum(r["sent"] or 0 for r in rows.values()) / total_n if total_n else 0.0
    out = []
    for r in await routines.all_routines(db, "stream"):
        sid = r["_config"]["stream"]["id"]
        y = rows.get(f"stream:{sid}")
        n, kept, sent = (y["n"], y["kept"] or 0, y["sent"] or 0) if y else (0, 0, 0)
        flag = ""
        if r["status"] != "active":
            flag = r["status"] + (f" ({r['health']})" if r.get("health") else "")
        elif n >= LOW_YIELD_AFTER and kept == 0:
            flag = "low yield"
        elif n >= LOW_YIELD_AFTER and (kept / n < overall * NOISY_SHARE
                                       or (n * reached >= EXPECTED and sent / n < reached * NOISY_SHARE)):
            flag = "noisy"   # little kept, or little of it ever reaches the owner where the intake's rate says it should
        elif n == 0:
            flag = "nothing in a month"
        out.append({"routine": r, "id": sid, "n": n, "kept": kept, "sent": sent, "flag": flag})
    return out


async def sample(db: Database, source_id: str, n: int = SAMPLE) -> list[str]:
    """What a source brought lately, with what became of each and why: what the kept differ from the noise by."""
    rows = await db.fetchall(
        "SELECT c.title, c.status, (SELECT d.reason FROM decisions d WHERE d.candidate_id = c.id ORDER BY d.id DESC LIMIT 1) AS why "
        "FROM candidates c JOIN events e ON e.id = c.event_id WHERE e.source = ? ORDER BY c.id DESC LIMIT ?",
        (f"stream:{source_id}", n))
    return [f"{r['status']}: {r['title'][:90]}" + (f" ({r['why'][:140]})" if r["why"] else "") for r in rows]


async def source_yield(db: Database, days: int = 30) -> str:
    """The sources for Researcher's review: the yield of each, and for the weak ones what they brought."""
    yields = await source_yields(db, days)
    if not yields:
        return "Källor: inga bevakningar ännu."
    total_n = sum(y["n"] for y in yields) or 1
    lines = [f"- {ref(y['routine'])} {y['id']}: {y['n']} in, {y['kept']} kept"
             + (f" ({100 * y['kept'] / y['n']:.0f} %)" if y["n"] else "") + f", {y['sent']} reached the owner"
             + (f" · {y['flag']}" if y["flag"] else "") for y in yields]
    text = f"Källor senaste {days} dagarna (in · kept · sent or fetched by the owner; the whole intake keeps " \
           f"{100 * sum(y['kept'] for y in yields) / total_n:.0f} %, and {100 * sum(y['sent'] for y in yields) / total_n:.1f} % reaches the owner):\n" + "\n".join(lines)
    weak = [y for y in yields if y["flag"] in ("noisy", "low yield")]
    for y in weak[:4]:
        if rows := await sample(db, y["id"]):
            text += f"\n\nSenast från {y['id']} ({y['flag']}):\n" + "\n".join(f"  - {r}" for r in rows)
    return text


class Calendar:
    """Ticks every few minutes: wakes the owners of what is due, once per date."""

    def __init__(self, db: Database, tz: str, wake: Callable[[str, str], None], speak=None,
                 quiet: Callable[[], Awaitable[bool]] | None = None, desk: Callable[[], Awaitable[None]] | None = None):
        self.db = db
        self.desk = desk            # Manager's desk: when set, a step for the owner is offered to it instead of said at once
        self.tz = ZoneInfo(tz)
        self.wake = wake            # (role, reason) -> schedules that role's run
        self.speak = speak          # the chat's speak: for steps that tell or ask the owner
        self.quiet = quiet          # async () -> True during quiet hours or when the owner asked for quiet

    async def tick(self, now: datetime | None = None) -> list[str]:
        now = now or datetime.now(self.tz)
        done: list[str] = []
        items = Items(self.db)
        for q in await items.find("question", status="asked", where="json_extract(data, '$.asked_at') < ?",
                                  args=(f"{now - UNANSWERED_AFTER:%Y-%m-%dT%H:%M}",)):
            await items.update(q["id"], "system", status="unanswered", note="inget svar på en vecka")
            done.append(f"{ref(q)} obesvarad")
        roles: dict[str, list[str]] = {}
        for item in await due_items(self.db, now):
            key = f"due.woken.{item['id']}"
            if await self.db.kv_get(key) == item["review_at"]:
                continue   # already woken for this date
            if item["form"] == "step" and item["owner"] == "assistant" and item.get("action") in OWNER_FACING:
                if self.desk is not None:
                    await self._offer(item)   # the desk chooses the moment (7 Nov: steps went out at 06:31, the minute the night ended)
                elif self.speak is None or (self.quiet and await self.quiet()):
                    continue   # later, when the owner can be reached
                elif not await self._tell(item):
                    continue
            elif item["owner"]:
                roles.setdefault(item["owner"], []).append(ref(item))
            await self.db.kv_set(key, item["review_at"])
            done.append(f"{ref(item)} → {item['owner']}")
        from agent import threads

        await threads.deadlines(self.db, now)
        for f in await threads.due(self.db, now):
            key = f"due.woken.follow.{f['id']}"
            if await self.db.kv_get(key) == f["look_at"]:
                continue
            await self.db.kv_set(key, f["look_at"])
            roles.setdefault(f["role"], []).append(f"tråd #{f['item_id']}")
            done.append(f"tråd {f['item_id']} → {f['role']}")
        for role, refs in roles.items():
            self.wake(role, "dags: " + ", ".join(refs))
        if self.desk is not None and any(d.endswith("→ assistant") for d in done):
            await self.desk()
        if done:
            log.info("calendar: %s", "; ".join(done))
        return done

    async def _offer(self, item: dict) -> None:
        """A step for the owner whose date has come joins the outbox like a finding; the desk decides when, and it is done
        when it goes out (agent/pipeline/outbox.py)."""
        from agent.pipeline.outbox import STEP, add_candidate

        items = Items(self.db)
        parent = await items.get(item["parent_id"]) if item["parent_id"] else None
        waited = await items.get(parse_ref(item["after"])) if item.get("after") and parse_ref(item["after"]) else None
        what = "Fråga ägaren" if item["action"] == "ask_owner" else "Berätta för ägaren"
        if waited is not None:
            body = (f"Ett löfte att återkomma ({ref(item)}): {item['title']}. Det väntade på {ref(waited)} ({waited['title']}); "
                    f"läs vad det blev och säg hur det står till.")
        else:
            body = (f"{what} ({ref(item)}): {item['title']}. Klart när: {item.get('done_when', '')}."
                    + (f" Det tjänar: {parent['title']}." if parent else "") + _answer(parent))
        await add_candidate(self.db, kind=STEP, title=item["title"], body=body,
                            features={"relevance": "high", "step": item["id"],
                                      "reason": f"Ett steg i en plan, med dagens datum ({ref(item)})."})

    async def _tell(self, item: dict) -> bool:
        from agent.pipeline.outbox import AlreadySaid

        items = Items(self.db)
        parent = await items.get(item["parent_id"]) if item["parent_id"] else None
        what = "ask the owner" if item["action"] == "ask_owner" else "tell the owner"
        waited = await items.get(parse_ref(item["after"])) if item.get("after") and parse_ref(item["after"]) else None
        if waited is not None:   # a promise that waited for something: say what came of it, or where it stands
            over = waited["status"] in FORMS[waited["form"]].closed
            instruction = (f"You promised the owner to come back about this: {item['title']}. It waited for {ref(waited)} "
                           f"({waited['title']}), which is " + ("now done" if over else f"not done yet ({waited['status']})") + ". "
                           f"Read {ref(waited)} for what came of it" + ("" if over else " and where it stands, and say so honestly")
                           + ", and tell them briefly, in your own words.")
        else:
            instruction = (f"It is time for a step of a plan: {what} now. Step: {item['title']}. Done when: {item.get('done_when', '')}."
                           + (f" It serves: {parent['title']}." if parent else "") + _answer(parent)
                           + " Look it up (read the step and what it serves) if you need the details; write it in your own words, and "
                           "say briefly why it matters to them now.")
        try:
            ids = await self.speak(instruction, about={ref(item)} | ({ref(waited)} if waited else set()))
        except AlreadySaid:
            ids = [0]
        except Exception as e:
            log.warning("couldn't do step %s: %s", ref(item), e)
            return False
        if not ids:
            return False
        await Items(self.db).update(item["id"], "assistant", status="done", data={"result": "Sagt till ägaren."}, note="levererat")
        return True



NOW_DATES = "## Datum (skrivs av koden)"


async def dates_text(db: Database, now: datetime, days: int = 60) -> str:
    """Deadlines, steps with dates and bookings ahead, from layer 2: added to now.md by the code, so a rewrite of the
    file can't lose them (the Google section vanished in a test on 19 Oct)."""
    until = f"{now + timedelta(days=days):%Y-%m-%d}"
    rows: list[tuple[str, str]] = []
    for a in await Items(db).find("aim", open_only=True, where="json_extract(data, '$.deadline') BETWEEN ? AND ?",
                                  args=(f"{now:%Y-%m-%d}", until)):
        rows.append((a["deadline"], f"sista dag för {ref(a)} {a['title']}"))
    for s in await Items(db).find("step", open_only=True, where="review_at IS NOT NULL AND review_at <= ?", args=(until,)):
        rows.append((s["review_at"], f"steg {ref(s)} ({s['owner']}): {s['title']}"))
    utc_until = (now + timedelta(days=days)).astimezone(ZoneInfo("UTC")).isoformat()
    for b in await db.fetchall("SELECT id, due_at, title FROM bookings WHERE status = 'planned' AND due_at <= ? ORDER BY due_at", (utc_until,)):
        local = datetime.fromisoformat(b["due_at"]).astimezone(now.tzinfo)
        rows.append((f"{local:%Y-%m-%d %H:%M}", f"bokning #B{b['id']}: {b['title']}"))
    rows.sort()
    return NOW_DATES + "\n" + ("\n".join(f"- {when}: {what}" for when, what in rows) or "- Inget med datum de närmaste två månaderna.")


async def write_now(db: Database, path, now: datetime, text: str | None = None) -> None:
    """now.md: Director's own words (text, or what is there) and then the dates, always fresh."""
    own = text if text is not None else (path.read_text() if path.exists() else "# Nu\n")
    own = own.split(NOW_DATES)[0].rstrip()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(own + "\n\n" + await dates_text(db, now) + "\n")



def _answer(parent: dict | None) -> str:
    """A step that serves an answered question carries the answer, so whoever tells the owner has it at hand."""
    if parent and parent["form"] == "question" and parent.get("answer"):
        return f" Svaret: {parent['answer']}"
    return ""


def starter(wake: Callable[[str, str], None]):
    """An Items watcher: a research step another role (or the code) gives Researcher wakes it at once. The step's date
    is when the answer is needed at the latest, not when the work starts (22 Oct: a hobby question asked on 16 Oct
    had a step dated 4 Nov, and nothing happened until then). Spaced by the waker, so it can't loop."""

    async def start(db: Database, item: dict) -> None:
        if (item["form"] == "step" and item["owner"] == "researcher" and item["status"] == "planned"
                and item["by"] != "researcher" and item["created_at"] == item["updated_at"]):
            wake("researcher", f"nytt steg {ref(item)}: {item['title']}")

    return start


def follower(tz: str):
    """An Items watcher: when something is over, the open steps that waited for it are due now, so a promise like
    "jag hör av mig när planen är klar" is kept when it happens rather than at a guessed time."""
    zone = ZoneInfo(tz)

    async def follow(db: Database, item: dict) -> None:
        if item["status"] not in FORMS[item["form"]].closed:
            return
        items = Items(db)
        now = stamp(datetime.now(zone))
        for step in await items.find("step", open_only=True, where="json_extract(data, '$.after') = ?", args=(ref(item),)):
            if not step["review_at"] or step["review_at"] > now:
                await items.update(step["id"], "system", review_at=now, note=f"{ref(item)} är klart")

    return follow


async def earlier_runs(db: Database, role: str, tz: str, n: int = 3) -> str:
    """What the role concluded in its last slow runs, so a run takes up the thread and thinks on from it instead of
    starting over (24 Oct: "det är ett pågående arbete")."""
    from agent.situation import FAST
    from agent.vocab import kinds_of, task_name

    kinds = [k for k in kinds_of(role) if k not in FAST and k != "chat"]
    if not kinds:
        return ""
    rows = await db.fetchall(
        f"SELECT kind, finished_at, summary FROM claude_runs WHERE kind IN ({','.join('?' * len(kinds))}) AND summary IS NOT NULL "
        "AND is_error = 0 ORDER BY id DESC LIMIT ?", (*kinds, n))
    zone = ZoneInfo(tz)
    lines = []
    for r in rows:
        when = datetime.fromisoformat(r["finished_at"][:19] + "+00:00").astimezone(zone)
        lines.append(f"- {when:%d/%m} {task_name(r['kind']).lower()}: {' '.join(r['summary'].split())[:900]}")
    return ("\n\n### Dina senaste körningar (vad du kom fram till: ta upp tråden och tänk vidare)\n" + "\n".join(lines)) if lines else ""


async def pulse(db: Database, now: datetime) -> str:
    """Manager's overview of how Audax and the owner are in touch: how alive the conversation is, every contact the
    office made lately and how it landed, and what waits to be asked (instance/granskning/2026-10-26-omgang-6-kontakt.md).
    Nothing here is a threshold: it is what Manager judges the rhythm by."""
    from agent.threads import outcome

    def days_since(row) -> float | None:
        if not row or not row["t"]:
            return None
        return (datetime.now(ZoneInfo("UTC")) - datetime.fromisoformat(row["t"][:19] + "+00:00")).total_seconds() / 86400

    def ago(d: float | None) -> str:
        return "aldrig" if d is None else "i dag" if d < 1 else f"för {d:.0f} dagar sedan"

    wrote = days_since(await db.fetchone("SELECT max(created_at) AS t FROM messages WHERE direction = 'in'"))
    lines = [f"Ägaren skrev senast: {ago(wrote)}"]
    sent = await db.fetchall("SELECT id, created_at, text FROM messages WHERE direction = 'out' AND origin = 'proactive' "
                             "AND created_at >= datetime('now', '-14 days') ORDER BY id")
    if sent:
        lines.append(f"Kontoret hörde av sig {len(sent)} gånger de senaste två veckorna:")
        for m in sent[-10:]:
            when = datetime.fromisoformat(m["created_at"][:19] + "+00:00").astimezone(now.tzinfo)
            lines.append(f"  - {when:%d/%m %H:%M} \"{' '.join(m['text'].split())[:90]}\" → {await outcome(db, m['id'])}")
    else:
        lines.append("Kontoret har inte hört av sig de senaste två veckorna.")
    items = Items(db)
    waiting = await items.find("question", status="open", where="json_extract(data, '$.to') = 'owner'", limit=20)
    asked = await items.find("question", status="asked", where="json_extract(data, '$.to') = 'owner'", limit=20)
    lines.append(f"Rollernas frågor till ägaren: {len(waiting)} väntar på att ställas, {len(asked)} ställda utan svar än.")
    lines += await signals(db)
    return "Kontakten med ägaren:\n" + "\n".join(f"- {x}" if not x.startswith("  ") else x for x in lines)


async def signals(db: Database, days: int = 14) -> list[str]:
    """What the owner's behaviour says, beside what they say: users rarely know or tell what they want from a system,
    but it shows in what they do (omgång 7). Signals to interpret, not targets."""
    since = f"-{days} days"
    msgs = await db.fetchall("SELECT direction, created_at, length(text) AS n FROM messages WHERE created_at >= datetime('now', ?) ORDER BY created_at", (since,))
    started, prev = 0, None
    for m in msgs:
        if m["direction"] == "in" and (prev is None or (datetime.fromisoformat(m["created_at"][:19]) - datetime.fromisoformat(prev[:19])).total_seconds() > 3 * 3600):
            started += 1
        prev = m["created_at"]
    owner = [m for m in msgs if m["direction"] == "in"]
    lengths = sorted(m["n"] for m in owner)
    more = await db.fetchone("SELECT count(*) AS n FROM feedback WHERE signal = 'shelf_pull' AND created_at >= datetime('now', ?)", (since,))
    reactions = await db.fetchall("SELECT value, count(*) AS n FROM feedback WHERE signal = 'reaction' AND created_at >= datetime('now', ?) GROUP BY value", (since,))
    days_active = len({m["created_at"][:10] for m in owner})
    return [f"Vad beteendet säger (senaste {days} dagarna; signals to interpret, not targets):",
            f"  - ägaren startade själv {started} samtal, skrev {len(owner)} meddelanden på {days_active} dagar"
            + (f", typiskt {lengths[len(lengths) // 2]} tecken långa" if lengths else ""),
            f"  - bad om mer (hämtade från det sparade, \"något nytt?\"): {more['n']} gånger",
            "  - reaktioner: " + (", ".join(f"{r['value']}×{r['n']}" for r in reactions) or "inga")]
