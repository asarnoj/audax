"""Director: what matters to the owner, and what does Audax see that they don't? (docs/MODEL.md)

Two loops, both in the background, never talking to the owner directly:
- understand (daily, Sonnet): keeps the picture (its beliefs about the owner), the goals and what the owner goes for (#S) current,
  and steers the search
- reflect (a routine, about every other day; Opus, medium effort, web search): thinks deeply, checks ideas, and occasionally
  shares one through the outbox, where the dispatcher and Manager's policy still decide when. It runs after the night's
  review, on a picture just made current, and carries no review, points or inbox: the housekeeping is the review's.
  (16 Nov: run instead of the review, the reflection inherited all of it, and spent its turns on points and statuses;
  no new idea came from it in eleven days.)

Python gathers the facts, Claude judges and writes beliefs, aims, steps, experiments and questions with the office's
tools during its run (agent/office_tools.py); Python applies the rest: posts to the other roles (agent/posts.py),
ideas as outbox candidates. Its texts (direction/person.md, now.md, the working memory) are views of the records
(agent/views.py); what carries it from night to night is its beliefs and the focus each run leaves (docs/MODEL.md).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from agent import crosscheck, assumptions, search_map, thoughts, trail, views
from agent.due import answered_since, earlier_runs, review
from agent.beliefs import add_practice
from agent.items import Items
from agent.office_tools import build_office_tools, describe_forms
from agent.pursuits import Pursuits
from agent.claude_gate import ClaudeGate, ClaudeTask, Priority, QuotaPaused
from agent.config import Settings
from agent.db import Database
from agent.posts import ROLES, Posts
from agent.memory import MemoryRepo
from agent.prompts import prompt as prompt_template
from agent.research import load_research
from agent.schedule import Schedule, utc_iso
from agent.tools import build_canvas_tools, build_github_tools, build_mail_tools, build_web_tools

log = logging.getLogger(__name__)

LAST_KEY = "director.last_{mode}"
WORKING_MEMORY = "arbetsminne/director.md"
LEVEL = {"type": "string", "enum": ["low", "medium", "high"]}
SCHEMA = {
    "type": "object",
    "properties": {
        "posts": {
            "type": "array",
            "description": "Notes, orders or feedback to another role (not to the owner). They read it at their next run.",
            "items": {
                "type": "object",
                "properties": {
                    "to": {"type": "string", "enum": ["manager", "researcher"]},
                    "kind": {"type": "string", "enum": ["note", "order", "feedback"]},
                    "body": {"type": "string", "description": "Swedish"},
                    "urgent": {"type": "boolean", "description": "Start the recipient now; only works when the owner's words started this"},
                    "until": {"type": ["string", "null"], "description": "An order: YYYY-MM-DD it holds until (default two weeks)"},
                },
                "required": ["to", "kind", "body"],
            },
        },
        "withdraw": {
            "type": "array",
            "description": "Orders and feedback of yours (listed in the review) that no longer serve: withdrawn now",
            "items": {"type": "object", "properties": {"id": {"type": "string"}, "why": {"type": "string", "description": "Swedish"}},
                      "required": ["id", "why"]},
        },
        "thoughts": thoughts.SCHEMA,
        "focus": {"type": "string", "description": "Swedish, a few lines with ids: what you are trying to find out about the owner "
                                                   "now and how, and what you are working on; your next run starts from it"},
        "lessons": {"type": "array", "items": {"type": "string"},
                    "description": "Swedish: lessons about how the office works that every role should know; each becomes a practice belief (#U) resting on this run; usually none"},
        "summary": {"type": "string", "description": "Swedish. What you did in this run and why, briefly: the run's own account"},
        "triage_review": crosscheck.SCHEMA,
    },
    "required": ["focus", "summary"],
}


class Director:
    def __init__(self, settings: Settings, db: Database, gate: ClaudeGate, memory: MemoryRepo, schedule: Schedule):
        self.settings = settings
        self.db = db
        self.gate = gate
        self.memory = memory
        self.schedule = schedule
        self.posts = Posts(db)
        self._lock = asyncio.Lock()  # one Director at a time: its notebook has one writer
        self._seen_posts: list[int] = []
        self._triage_shown: list[int] = []   # the sample of triage in this run's review (agent/crosscheck.py)
        self._chain_from_owner = False
        self.tz = ZoneInfo(settings.timezone)
        self.windows = None  # async () -> str, set when windows (GitHub, notes, ...) exist
        self.github = None  # read-only GitHubReader for digging deeper during reflection
        self.web = None  # WebReader
        self.mail = None  # read-only MailReader: the daily review only (isolation, see run())
        self.canvas = None  # read-only CanvasReader: like the mail, the daily review only

    # --- run --------------------------------------------------------------

    async def run(self, mode: str = "understand") -> dict | None:
        assert mode in ("understand", "reflect")
        async with self._lock:
            return await self._run(mode)

    async def _run(self, mode: str) -> dict | None:
        now = datetime.now(self.tz)
        last = await self.db.kv_get(LAST_KEY.format(mode=mode))
        since = datetime.fromisoformat(last) if last else now - timedelta(days=7 if mode == "reflect" else 2)
        if mode == "reflect":
            since = min(since, now - timedelta(days=7))
        await views.write(self.db, self.memory.path, now, "director")   # the views as current as the records, for this run to read
        first_picture = await self._no_picture()
        if first_picture:  # a first picture of a person needs the whole history, not just the latest messages
            since = now - timedelta(days=60)
        since_sql = since.astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%d %H:%M:%S")

        reflect = mode == "reflect"
        inbox = [] if reflect else await self.posts.inbox("director")   # the review acts on the posts
        self._seen_posts = [p["id"] for p in inbox]
        self._chain_from_owner = any(p["from_owner"] for p in inbox)
        context = {
            "now": f"{now:%Y-%m-%d %H:%M} ({['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'][now.weekday()]})",
            "working_memory": self.memory.read(WORKING_MEMORY) + await earlier_runs(self.db, "director", self.settings.timezone),
            "direction": self._direction(),
            "memory": self.memory.read("profile.md", "lardomar.md"),
            "time": await self._time(now),
            "conversation": (
                "[There is no picture of the person yet. Build a first one from the whole history below and the memory above: "
                "what was said (the Assistant keeps it as beliefs), and what you infer, as patterns and hypotheses with evidence.]\n"
                if first_picture
                else ""
            )
            + await self._conversation(since_sql, full=(mode == "understand")),
            "notes": Posts.format(inbox),
            "missions": await self._search_report(),
            "windows": await self._windows(mode),
            "records": await Pursuits(self.db, self.settings.timezone).overview() + "\n\n" + await Pursuits(self.db).stats(),
            "review": "" if reflect else await review(self.db, "director", now, self.memory.path) + await self._triage_sample(mode, now),
            "answers": "" if reflect else await self._answers(last),
            "beliefs": await self._beliefs(),
            "forms": describe_forms("director"),
        }
        if reflect:
            context["idea_feedback"] = await self._idea_feedback()
        # Isolation: a run that reads mail never reaches new web addresses (so a mail can't make it leak data in a
        # URL). With mail connected, the daily review reads mail and has no web_read; the reflection has the web and
        # never sees mail. Canvas (teachers' and students' writing) is read the same way. WebSearch only sends a query
        # to the search provider, so both keep it.
        isolated = not reflect and (self.mail is not None or self.canvas is not None)
        tools = ["WebSearch", "Read(./memory/**)"] if reflect or self.web is not None else ["Read(./memory/**)"]
        mcp, names = build_office_tools(self.db, "director", memory=self.memory.path)   # beliefs, aims, steps, experiments, questions (agent/office_tools.py)
        tools = tools + names
        if reflect and self.github is not None:
            gh, names = build_github_tools(self.github)
            mcp, tools = {**mcp, **gh}, tools + names
        if self.web is not None and not isolated:
            w, names = build_web_tools(self.web)
            mcp, tools = {**mcp, **w}, tools + names
        if isolated and self.mail is not None:
            m, names = build_mail_tools(self.mail)
            mcp, tools = {**mcp, **m}, tools + names
        if isolated and self.canvas is not None:
            c, names = build_canvas_tools(self.canvas)
            mcp, tools = {**mcp, **c}, tools + names
        try:
            result = await self.gate.run(
                ClaudeTask(
                    kind=f"director_{mode}",
                    prompt=(prompt_template("director") + "\n\n" + prompt_template(f"director_{mode}")).format(**context),
                    priority=Priority.MANAGER,
                    model=self.settings.models.reflect if reflect else self.settings.models.director,
                    effort="medium",   # thorough, not the most expensive; without it the review answered without thinking (30 Oct)
                    allowed_tools=tools,
                    mcp_servers=mcp,
                    output_schema=SCHEMA,
                    max_turns=60 if reflect else 30,
                )
            )
        except QuotaPaused:
            log.info("director %s postponed: quota paused", mode)
            return None
        if result.is_error or not isinstance(result.structured, dict):
            log.warning("director %s failed: %s", mode, result.error)
            return None
        await self.apply(result.structured, mode, now)
        await self.db.kv_set(LAST_KEY.format(mode=mode), now.isoformat())
        await views.write(self.db, self.memory.path, now, "director")   # the run's focus and what it changed
        try:
            log.info("person.md: %s", await views.write_person(self.db, self.gate, self.settings, self.memory.path))
        except QuotaPaused:
            log.info("person.md postponed: quota paused")
        await self.memory.commit_if_changed(f"vyer efter director {mode} {now:%Y-%m-%d %H:%M}", by="director")
        return result.structured

    async def apply(self, out: dict, mode: str, now: datetime) -> list[str]:
        changes: list[str] = []
        if lessons := await add_practice(self.db, self.memory.path, "director", out.get("lessons") or [], now):   # a lesson is a practice belief (omgång 13)
            changes += [f"lärdom: {x}" for x in lessons]
        changes += await thoughts.add(self.db, "director", out.get("thoughts"), self.settings.timezone)
        if self._triage_shown:
            changes += await crosscheck.apply_review(self.db, out.get("triage_review"), self._triage_shown,
                                                     now.astimezone(ZoneInfo("UTC")).isoformat())
            self._triage_shown = []

        for w in out.get("withdraw") or []:
            m = re.search(r"\d+", str(w.get("id", "")))
            if m and await self.posts.withdraw(int(m.group()), "director", w.get("why", "")):
                changes.append(f"order #P{m.group()} återkallad: {w.get('why', '')}")
        for p in out.get("posts") or []:
            if p.get("to") in ROLES and p["to"] != "director":
                pid = await self.posts.send(
                    "director", p["to"], p.get("kind", "note"), p["body"], from_owner=self._chain_from_owner, wake=bool(p.get("urgent")),
                    until=p.get("until"),
                )
                changes.append(f"post #P{pid} till {p['to']}")
        await self.posts.handled(self._seen_posts, f"läst av Director ({mode} {now:%Y-%m-%d})")
        self._seen_posts = []
        await trail.account("\n".join([(out.get("summary") or "").strip(), *(f"- {c}" for c in changes)]))
        await self.memory.commit_if_changed(f"director {mode} {now:%Y-%m-%d %H:%M}", by="director")
        log.info("director %s: %s", mode, "; ".join(changes) or "inga ändringar")
        return changes

    # --- context ----------------------------------------------------------

    async def _triage_sample(self, mode: str, now: datetime) -> str:
        """The daily review checks the fast skill that is Director's own (omgång 14, B)."""
        self._triage_shown = []
        if mode != "understand":
            return ""
        last = await self.db.kv_get(crosscheck.KEY)
        since = (datetime.fromisoformat(last) if last else now - timedelta(days=1)).astimezone(ZoneInfo("UTC"))
        text, self._triage_shown = await crosscheck.triage_sample(self.db, since.strftime("%Y-%m-%d %H:%M:%S"))
        return "\n\n" + text if text else ""

    async def reflection_due(self) -> bool:
        """Whether tonight is a reflection: Director's own routine (#N, config {"skill": "director_reflect", "every_days":
        N}) says how often. Without one, about every other day."""
        every = 2.0
        for r in await Items(self.db).find("routine", status="active", owner="director"):
            try:
                config = json.loads(r.get("config") or "{}")
            except ValueError:
                continue
            if config.get("skill") == "director_reflect":
                every = float(config.get("every_days") or every)
        last = await self.db.kv_get(LAST_KEY.format(mode="reflect"))
        return last is None or datetime.now(self.tz) - datetime.fromisoformat(last) >= timedelta(days=every) - timedelta(hours=3)

    async def _answers(self, last: str | None) -> str:
        """Questions Director asked that were answered (or went unanswered) since its last run."""
        since = (datetime.fromisoformat(last).astimezone(ZoneInfo("UTC")) if last else datetime.now(ZoneInfo("UTC")) - timedelta(days=2))
        found = await answered_since(self.db, "director", since.strftime("%Y-%m-%d %H:%M:%S"))
        return "\n".join(f"- {Items.line(q)}: " + (q.get("answer") or "inget svar") for q in found) or "None."

    async def _beliefs(self) -> str:
        rows = await Items(self.db).find("belief", status="current", owner="director")
        return "\n".join(
            f"- {Items.line(b)}" + "".join(f" · {k} {b[k]}" for k in ("confidence", "bubble", "subject") if b.get(k))
            for b in rows) or "None yet: your conclusions about the owner become beliefs (kind pattern, value or hypothesis, source inferred)."

    async def _windows(self, mode: str) -> str:
        parts = [await self.windows() if self.windows else "No windows connected yet."]
        if mode == "understand" and self.mail is not None:
            try:
                parts.append(await self.mail.window())
            except Exception as e:  # a broken mail token must not stop the Director
                log.warning("mail window failed: %s", e)
                parts.append(f"Mail: couldn't be read this time ({type(e).__name__}).")
        if mode == "understand" and self.canvas is not None:
            try:
                parts.append(await self.canvas.window())
            except Exception as e:  # nor a broken Canvas token
                log.warning("canvas window failed: %s", e)
                parts.append(f"Canvas: couldn't be read this time ({type(e).__name__}).")
        return "\n\n".join(parts)

    async def _no_picture(self) -> bool:
        """No interpretation of the owner yet: a first picture needs the whole history, not the latest messages."""
        return not await Items(self.db).find("belief", kind=("pattern", "hypothesis"), limit=1)

    def _direction(self) -> str:
        return self.memory.read("direction/person.md", "direction/now.md") or "Empty."

    async def _time(self, now: datetime) -> str:
        """Where the owner's time went last week and where it's going, by kind of session."""
        past = await self.schedule.slots(now - timedelta(days=7), now)
        hours: dict[str, float] = defaultdict(float)
        for s in past:
            if not s.all_day:
                hours[s.summary] += (s.end - s.start).total_seconds() / 3600
        ahead = await self.schedule.slots(now, now + timedelta(days=14))
        lines = ["Last 7 days (hours):"] + [f"- {k}: {v:.1f}" for k, v in sorted(hours.items(), key=lambda x: -x[1])[:12]]
        lines.append("Next 14 days:")
        lines += [
            f"- {['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'][s.start.weekday()]} {s.start:%d/%m %H:%M} {s.summary}" + (" [?]" if s.relevance == "unknown" else "")
            for s in ahead[:25]
        ]
        return "\n".join(lines)

    async def _conversation(self, since: str, full: bool) -> str:
        rows = await self.db.fetchall("SELECT direction, origin, text, created_at FROM messages WHERE created_at >= ? ORDER BY id", (since,))
        limit = 1500 if full else 400
        lines = []
        for r in rows[-120:]:
            who = "owner" if r["direction"] == "in" else "Audax"
            text = r["text"] if len(r["text"]) <= limit else r["text"][:limit] + "…"
            d = datetime.fromisoformat(r["created_at"] + "+00:00").astimezone(self.tz)
            lines.append(f"{d:%d/%m %H:%M} {who}: {text}")
        return "\n".join(lines) or "Nothing."


    async def _search_report(self) -> str:
        """What Director ordered from Researcher, and what each mission delivered: the basis for feedback."""
        lines = []
        for t in load_research():
            if not t.enabled:
                continue
            lines.append(f"### {t.id}\nGoal: {t.goal}\nScope: {t.scope}")
            lines.append(await search_map.deliveries(self.db, t.id))
            cov = await self.db.fetchone("SELECT created_at, recall FROM coverage WHERE mission = ? ORDER BY id DESC LIMIT 1", (t.id,))
            if cov and cov["recall"] is not None:
                lines.append(f"Researcher's latest coverage audit ({cov['created_at'][:10]}): {cov['recall']:.0%} of an independent benchmark reached.")
        return "\n\n".join(lines) or "No missions yet."

    async def _idea_feedback(self) -> str:
        return await thoughts.outcomes(self.db, "director") or "No thoughts shared yet."
