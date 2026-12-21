"""Researcher's slow task: planning the search (docs/MODEL.md). How do we find what exists, and what do we miss?

Researcher owns the method: the search missions (Director orders them) and their query portfolios, kept in their
routines; the maps of each search space (its texts); the watched sources with their pace; and the steps of Director's
plans that are its to do. It plans
weekly, or sooner when Director sends an order or feedback, when a mission's portfolio runs thin, or when a mission has
gone quiet. Its fast task is the search missions themselves (agent/research.py), which aim their exploring at the gaps
the maps name. It never reads mail, so it can check addresses on the web (isolation, docs/OPERATIONS.md).

Python gathers the facts, Claude judges, Python applies the result.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from agent import direction_ops as ops, views
from agent import estimates, search_map, thoughts, trail
from agent.claude_gate import ClaudeGate, ClaudeTask, Priority, QuotaPaused
from agent.config import Settings
from agent.db import Database
from agent.memory import MemoryRepo
from agent.posts import ROLES, Posts
from agent.prompts import prompt as prompt_template
from agent.due import due_items, earlier_runs, review
from agent.forms import FormError
from agent.beliefs import add_practice
from agent.items import Items, parse_ref, ref
from agent.office_tools import build_office_tools
from agent import parts
from agent.pursuits import Pursuits
from agent.research import Portfolio, load_research
from agent.tools import build_web_tools

log = logging.getLogger(__name__)

LAST_KEY = "researcher.last_plan"
WORKING_MEMORY = "arbetsminne/researcher.md"
DEEP_KEY = "research.deep_requested.{id}"
PLAN_EVERY = timedelta(days=7)

SCHEMA = {
    "type": "object",
    "properties": {
        "steps": {
            "type": "array",
            "description": "Every open step of yours (the list below), with what you did about it in this run",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "#T…"},
                    "outcome": {"type": "string", "enum": ["done", "waiting", "dropped"]},
                    "result": {"type": "string", "description": "Swedish. done: the answer, with sources and dates. waiting: why, and "
                                                             "what you will do and when. dropped: why it was the wrong question"},
                },
                "required": ["id", "outcome", "result"],
            },
        },
        "missions": {
            "type": "array",
            "description": "Add, update or disable a search mission (orders come from Director)",
            "items": {
                "type": "object",
                "properties": {
                    "op": {"type": "string", "enum": ["add", "update", "disable"]},
                    "id": {"type": "string"},
                    "goal": {"type": ["string", "null"]},
                    "scope": {"type": ["string", "null"]},
                    "interval_days": {"type": ["number", "null"]},
                    "reason": {"type": "string"},
                },
                "required": ["op", "id", "reason"],
            },
        },
        "queries": {
            "type": "array",
            "description": "Changes to a mission's portfolio: add new queries aimed at its gaps, remove ones that don't pay",
            "items": {
                "type": "object",
                "properties": {"mission": {"type": "string"}, "op": {"type": "string", "enum": ["add", "remove"]},
                               "query": {"type": "string"}, "rationale": {"type": "string"}},
                "required": ["mission", "op", "query", "rationale"],
            },
        },
        "senses": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "op": {"type": "string", "enum": ["add_page", "add_feed", "add_company", "remove_company", "add_topic", "tune", "narrow", "disable"]},
                    "name": {"type": "string", "description": "Id of the page/feed, company name, or the topic's name"},
                    "url": {"type": "string", "description": "URL of the page/feed or the company's careers page; add_topic: the search query; "
                                                          "narrow: a narrower address for the same source (or empty to keep it); tune/disable: empty"},
                    "poll_minutes": {"type": ["number", "null"], "description": "tune: how often the sense is checked"},
                    "note": {"type": ["string", "null"], "description": "Swedish. What is worth something from this source (triage follows it); narrow: the new note, or null to keep it"},
                    "kind": {"type": ["string", "null"]},
                    "reason": {"type": "string"},
                },
                "required": ["op", "name", "reason"],
            },
        },
        "coverage_audit": {
            "type": "array",
            "description": "Only as part of an experiment (#E) of yours: check an independent benchmark against what is watched",
            "items": {
                "type": "object",
                "properties": {
                    "mission": {"type": "string"},
                    "benchmark": {"type": "array", "items": {"type": "string"}, "description": "Organisation or source names, 20-50"},
                    "note": {"type": "string", "description": "Swedish: how the benchmark was built"},
                },
                "required": ["mission", "benchmark", "note"],
            },
        },
        "deep_sweeps": {"type": "array", "items": {"type": "string"}, "description": "Missions that need one wide sweep soon"},
        "run_now": {"type": "array", "items": {"type": "string"}, "description": "Missions to run right away (an urgent order)"},
        "posts": {
            "type": "array",
            "description": "Reports or questions to another role (Director decides scope; questions for the owner go through Director)",
            "items": {
                "type": "object",
                "properties": {
                    "to": {"type": "string", "enum": ["director", "manager"]},
                    "kind": {"type": "string", "enum": ["note", "report", "question"]},
                    "body": {"type": "string", "description": "Swedish"},
                },
                "required": ["to", "kind", "body"],
            },
        },
        "thoughts": thoughts.SCHEMA,
        "focus": {"type": "string", "description": "Swedish, a few lines with ids: what you are trying to learn about the search now and what you wait for; your next run starts from it"},
        "lessons": {"type": "array", "items": {"type": "string"},
                    "description": "Swedish: lessons about how the office works that every role should know; each becomes a practice belief (#U) resting on this run; usually none"},
        "summary": {"type": "string", "description": "Swedish. What you did in this run and why, briefly: the run's own account"},
    },
    "required": ["steps", "missions", "queries", "senses", "focus", "summary"],
}


class ResearchPlanner:
    def __init__(self, settings: Settings, db: Database, gate: ClaudeGate, memory: MemoryRepo):
        self.settings = settings
        self.db = db
        self.gate = gate
        self.memory = memory
        self.tz = ZoneInfo(settings.timezone)
        self.posts = Posts(db)
        self.web = None  # WebReader, set by main
        self.start_mission: Callable[[str], None] | None = None  # set by main: run a mission now
        self._lock = asyncio.Lock()  # one Researcher at a time: its notebook has one writer
        self._seen_posts: list[int] = []
        self._chain_from_owner = False

    # --- when ---------------------------------------------------------------

    async def due(self) -> str | None:
        """Why a planning run is needed now, or None."""
        last = await self.db.kv_get(LAST_KEY)
        now = datetime.now(self.tz)
        if last is None or now - datetime.fromisoformat(last) >= PLAN_EVERY:
            return "weekly"
        if await self.posts.inbox("researcher"):
            return "inbox"
        if await due_items(self.db, now, "researcher"):
            return "steps due"
        if await Items(self.db).find("step", status="planned", owner="researcher", limit=1):
            return "steps to do"
        from agent import docket, search_points

        await search_points.sweep(self.db, now)   # noisy sources, queries that don't pay, quiet missions, test cases: points
        if n := await docket.new_since(self.db, "researcher", datetime.fromisoformat(last).astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%d %H:%M:%S")):
            return f"{n} new point(s) to decide"   # also a watched entry failing, the owner's words changed, a lesson due
        if now - datetime.fromisoformat(last) >= timedelta(days=1) and (left := await docket.open_points(self.db, "researcher", now.date())):
            return f"{len(left)} open point(s)"   # left for later or not reached: they wait a day, not a week
        return None

    async def run_if_due(self) -> dict | None:
        if reason := await self.due():
            return await self.run(reason)
        return None

    # --- run ----------------------------------------------------------------

    async def run(self, trigger: str = "requested") -> dict | None:
        async with self._lock:
            return await self._run(trigger)

    async def _run(self, trigger: str) -> dict | None:
        now = datetime.now(self.tz)
        inbox = await self.posts.inbox("researcher")
        self._seen_posts = [p["id"] for p in inbox]
        self._chain_from_owner = any(p["from_owner"] for p in inbox)
        await views.write(self.db, self.memory.path, now, "researcher")   # the maps and the working memory as current as the records
        context = {
            "now": f"{now:%Y-%m-%d %H:%M} ({['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'][now.weekday()]})",
            "trigger": trigger,
            "working_memory": self.memory.read(WORKING_MEMORY) + await earlier_runs(self.db, "researcher", self.settings.timezone),
            "notes": Posts.format(inbox),
            "known": await parts.known(self.db, "researcher_plan", tz=self.settings.timezone),
            "goals": await Pursuits(self.db, self.settings.timezone).overview(notes=False, ideas=False),
            "missions": await self._missions(),
            "steps": await self._steps(now),
            "review": await review(self.db, "researcher", now, self.memory.path),
        }
        tools = ["WebSearch", "Read(./memory/**)"]
        mcp, names = build_office_tools(self.db, "researcher", memory=self.memory.path)   # steps, questions, routines, rules (agent/office_tools.py)
        tools = tools + names
        own, names = self._tools()   # a mission's whole picture, and the sources: fetched when wanted (omgång 16)
        mcp, tools = {**mcp, **own}, tools + names
        if self.web is not None:
            w, names = build_web_tools(self.web)
            mcp, tools = {**mcp, **w}, tools + names
        try:
            result = await self.gate.run(
                ClaudeTask(
                    kind="researcher_plan",
                    prompt=prompt_template("researcher").format(**context),
                    priority=Priority.MANAGER,
                    model=self.settings.models.research,
                    allowed_tools=tools,
                    mcp_servers=mcp,
                    output_schema=SCHEMA,
                    max_turns=45,
                )
            )
        except QuotaPaused:
            log.info("researcher planning postponed: quota paused")
            return None
        if result.is_error or not isinstance(result.structured, dict):
            log.warning("researcher planning failed: %s", result.error)
            return None
        await self.apply(result.structured, now)
        await self.db.kv_set(LAST_KEY, now.isoformat())
        return result.structured

    async def _steps(self, now: datetime) -> str:
        """The steps of plans that are Researcher's to do: a question with a purpose and a date."""
        items = Items(self.db)
        rows = await items.find("step", open_only=True, owner="researcher", order="coalesce(review_at, '9999'), id")
        out = []
        for s in rows:
            parent = await items.get(s["parent_id"]) if s["parent_id"] else None
            extra = " · ".join(f"{k}: {s[k]}" for k in ("action", "done_when", "after") if s.get(k))
            out.append(f"- {Items.line(s)} · svar senast {s['review_at'] or '?'}" + (f" · {extra}" if extra else "")
                       + (f" · tjänar {ref(parent)} {parent['title']}" if parent else ""))
        return "\n".join(out) or "None."

    async def apply(self, out: dict, now: datetime) -> list[str]:
        changes: list[str] = []
        if missions := out.get("missions"):
            changes += await ops.apply_missions(self.db, missions)
        changes += await self._account_steps(out.get("steps") or [], now)
        known = {t.id for t in load_research()}
        changes += await self._queries(out.get("queries") or [], known)
        for s in out.get("senses") or []:
            if s["op"] == "tune" and s.get("poll_minutes"):
                changes.append(await ops.tune_sense(self.db, s["name"], s["poll_minutes"], s["reason"]))
            elif s["op"] == "disable":
                changes.append(await ops.disable_sense(self.db, s["name"], s["reason"]))
            elif s["op"] == "remove_company":   # to fix a company's address: remove_company, then add_company with the right careers page
                changes.append(await ops.remove_company(self.db, s["name"], s["reason"]))
            elif s["op"] == "narrow":
                changes.append(await ops.narrow_sense(self.db, s["name"], s.get("url") or None, s.get("note"), s["reason"]))
            elif not s.get("url"):
                continue
            elif s["op"] == "add_company":
                changes.append(await ops.add_company(self.db, s["name"], s["url"]))
            elif s["op"] == "add_topic":
                changes.append(await ops.add_topic(self.db, s["name"], s["url"], "sv" if any(c in s["url"] for c in "åäö") else "en", s.get("note") or ""))
            else:
                changes.append(await ops.add_page(self.db, s["name"], s["url"], s.get("note") or "", s.get("kind") or "event",
                                                  "rss" if s["op"] == "add_feed" else "page"))
        for a in out.get("coverage_audit") or []:
            if a["mission"] in known:
                changes.append(await search_map.audit(
                    self.db, a["mission"], a["benchmark"], a.get("note", ""), ops.WATCHLIST_FILE
                ))
        for mid in out.get("deep_sweeps") or []:
            if mid in known:
                await self.db.kv_set(DEEP_KEY.format(id=mid), now.isoformat())
                changes.append(f"djupsvep beställt: {mid}")
        for mid in out.get("run_now") or []:
            if mid in known and self.start_mission is not None:
                self.start_mission(mid)
                changes.append(f"körs nu: {mid}")
        for p in out.get("posts") or []:
            if p.get("to") in ROLES and p["to"] != "researcher":
                pid = await self.posts.send("researcher", p["to"], p.get("kind", "note"), p["body"])
                changes.append(f"post #P{pid} till {p['to']}")
        changes += await thoughts.add(self.db, "researcher", out.get("thoughts"), self.settings.timezone)
        if lessons := await add_practice(self.db, self.memory.path, "researcher", out.get("lessons") or [], now):   # a lesson is a practice belief (omgång 13)
            changes += [f"lärdom: {x}" for x in lessons]
        await self.posts.handled(self._seen_posts, f"läst av Researcher {now:%Y-%m-%d}")
        self._seen_posts = []
        await trail.account("\n".join([(out.get("summary") or "").strip(), *(f"- {c}" for c in changes)]))
        await views.write(self.db, self.memory.path, now, "researcher")   # the run's focus, and the maps from what it learned
        await self.memory.commit_if_changed(f"researcher {now:%Y-%m-%d %H:%M}", by="researcher")
        log.info("researcher planned: %s", "; ".join(changes) or "inga ändringar")
        return changes

    async def _account_steps(self, steps: list[dict], now: datetime) -> list[str]:
        """Each open step gets an outcome in the answer, so none lies untouched until its date (22–24 Oct: a hobby step
        waited for 4 Nov). The code writes it on the step; an open step left out is named in the run's account."""
        items = Items(self.db)
        out, seen = [], set()
        for s in steps:
            n = parse_ref(str(s.get("id") or ""))
            item = await items.get(n) if n else None
            if item is None or item["form"] != "step" or item["owner"] != "researcher":
                continue
            seen.add(n)
            status = {"done": "done", "waiting": "waiting", "dropped": "dropped"}[s["outcome"]]
            try:
                await items.update(n, "researcher", status=status, data={"result": s.get("result", "")}, note=s.get("result", "")[:300])
                out.append(f"{ref(item)} {status}")
            except FormError as e:
                out.append(f"{ref(item)}: {e}")
        left = [s for s in await items.find("step", open_only=True, owner="researcher") if s["id"] not in seen]
        if left:
            out.append("steg utan åtgärd: " + ", ".join(ref(s) for s in left))
        return out

    async def _queries(self, changes: list[dict], known: set[str]) -> list[str]:
        """Adds and removes queries in each mission's routine."""
        from agent import routines

        out = []
        for mission in known:
            mine = [c for c in changes if c.get("mission") == mission and c.get("query", "").strip()]
            if not mine:
                continue
            routine = await routines.find(self.db, "mission", mission)
            if routine is None:
                continue
            queries = list(routine["_config"]["mission"].get("queries") or [])
            added = [c["query"].strip() for c in mine if c["op"] == "add" and c["query"].strip() not in queries]
            gone = {c["query"].strip() for c in mine if c["op"] == "remove"}
            queries = [q for q in queries if q not in gone] + added
            await routines.put_mission(self.db, {**routine["_config"]["mission"], "queries": queries, "enabled": routine["status"] == "active"},
                                       "researcher", note="; ".join(f"{c['op']} \"{c['query']}\": {c.get('rationale', '')}" for c in mine)[:500])
            out.append(f"{mission}: {len(added)} nya sökfrågor, {len(gone & set(routine['_config']['mission'].get('queries') or []))} borttagna")
        return out

    # --- context ----------------------------------------------------------------

    async def _missions(self) -> str:
        """One line per mission: what it is for and how it goes. Its portfolio, deliveries, leads and map: `mission`."""
        lines = []
        for t in load_research():
            if not t.enabled:
                lines.append(f"- {t.id} (off): {t.goal[:120]}")
                continue
            st = await search_map.mission_stats(self.db, t.id)
            lines.append(f"- {t.id} (every {t.interval_days:g} days): {t.goal[:160]} · 30 d: {st['runs_30d']} runs, "
                         f"{st['findings_30d']} findings · kept in all {st['kept_total']}"
                         + (f", latest {st['last_kept'][:10]}" if st["last_kept"] else "") + f" · {st['queries']} queries"
                         + " · " + await estimates.per_mission(self.db, t.id))
        return "\n".join(lines) or "No missions yet."

    async def _mission(self, mission: str) -> str:
        """The whole picture of one mission: goal, portfolio, what it delivered, leads, coverage and its map."""
        t = next((t for t in load_research() if t.id == mission), None)
        if t is None:
            return f"No mission {mission!r}: " + ", ".join(x.id for x in load_research())
        lines = [f"### {t.id} ({'on' if t.enabled else 'off'}, every {t.interval_days:g} days)\nGoal: {t.goal}\nScope: {t.scope}"]
        q = sorted(await Portfolio(self.db, self.gate, self.memory, self.settings).stats(t.id, t.queries), key=lambda x: (-x["kept"], x["runs"]))
        lines.append("Portfolio (kept/runs · query): " + ("; ".join(f"{x['kept']}/{x['runs']} \"{x['query']}\"" for x in q) or "empty"))
        lines.append(await search_map.deliveries(self.db, t.id))
        lines.append(await search_map.overview(self.db, self.memory.path, t.id))
        return "\n\n".join(lines)

    async def _sources_text(self) -> str:
        from agent.due import source_yield

        return await source_yield(self.db) + "\n\n" + await self._senses()

    def _tools(self) -> tuple[dict, list[str]]:
        from claude_agent_sdk import tool

        from agent.tools import _text, create_sdk_mcp_server

        @tool("mission", "One search mission's whole picture: goal and scope, every query with kept/runs, what it delivered "
              "lately, the places it came across, the latest coverage audit, and its map.",
              {"type": "object", "properties": {"id": {"type": "string", "description": "the mission's id"}}, "required": ["id"]})
        async def mission(args: dict) -> dict:
            return _text(await self._mission(str(args["id"]).strip()))

        @tool("sources", "Every watched source: its last month (in, kept, reached the owner, flag), the pace and errors of each, "
              "the verified sources not yet in use, and how reading goes per domain.", {"type": "object", "properties": {}})
        async def sources(args: dict) -> dict:
            return _text(await self._sources_text())

        server = "researcher"
        return {server: create_sdk_mcp_server(server, tools=[mission, sources])}, [f"mcp__{server}__{n}" for n in ("mission", "sources")]

    async def _senses(self) -> str:
        lines = [await self._sense_pace(), self._catalog()]
        if self.web is not None:
            lines.append("Reading per domain (method successes/attempts), hardest first:\n" + await self.web.stats())
        return "\n\n".join(line for line in lines if line)

    async def _sense_pace(self) -> str:
        """Per sense: how often it's checked, how often something new turns up, and whether it's worth anything."""
        from agent.sources.streams import load_stream_configs

        stats = {r["stream"]: r for r in await self.db.fetchall("SELECT * FROM stream_stats")}
        kept = {
            r["source"]: (r["n"], r["kept"])
            for r in await self.db.fetchall(
                "SELECT e.source, count(*) AS n, sum(c.status IN ('sent', 'shelved', 'pulled', 'scheduled')) AS kept FROM events e "
                "LEFT JOIN candidates c ON c.event_id = e.id WHERE COALESCE(e.triaged_at, '') != 'baseline' "
                "AND e.created_at >= datetime('now', '-14 days') GROUP BY e.source"
            )
        }
        total = sum(n for n, _ in kept.values()) or 1
        lines = ["Pace and yield per sense (id · checked every · new per day · errors · kept/in 14 d · share of everything in):"]
        for c in load_stream_configs():
            st = stats.get(c.id)
            days = max((datetime.now(ZoneInfo("UTC")) - datetime.fromisoformat(st["first_poll"] + "+00:00")).total_seconds() / 86400, 0.1) if st and st["first_poll"] else None
            n, k = kept.get(c.source, (0, 0))
            lines.append(
                f"- {c.id} ({c.type}{'' if c.enabled else ', OFF'}) · every {c.poll_minutes:g} min · "
                + (f"{st['new'] / days:.1f} new/day, {st['errors']} errors" if st and days else "no statistics yet")
                + (f" (last error: {(st['last_error'] or '')[:80]})" if st and st["errors"] else "")
                + f" · {k or 0}/{n} · {100 * n / total:.0f}%"
            )
        top = max(kept.items(), key=lambda x: x[1][0], default=None)
        if top and top[1][0] / total > 0.4:
            lines.append(f"Note: {top[0]} accounts for {100 * top[1][0] / total:.0f}% of everything coming in. The intake is one-sided.")
        return "\n".join(lines)

    def _catalog(self) -> str:
        """Verified sources not yet in use (config/source_catalog.yaml)."""
        import yaml

        from agent.config import ROOT
        from agent.sources.streams import load_stream_configs

        path = ROOT / "config" / "source_catalog.yaml"
        if not path.exists():
            return ""
        cat = yaml.safe_load(path.read_text()) or {}
        used = {c.url for c in load_stream_configs()} | {str(c.params.get("query")) for c in load_stream_configs()}
        lines = ["Source catalogue, verified but not in use (add_feed / add_topic / add_page):"]
        for group, feeds in (cat.get("feeds") or {}).items():
            free = [f for f in feeds if f["url"] not in used]
            if free:
                lines.append(f"- feeds, {group}: " + ", ".join(f"{f['name']} <{f['url']}>" for f in free))
        free_topics = [t for t in cat.get("topics") or [] if t["query"] not in used]
        if free_topics:
            lines.append("- topics: " + ", ".join(f"{t['name']} [{t['query']}, {t['lang']}]" for t in free_topics))
        free_pages = [p for p in cat.get("pages") or [] if p["url"] not in used]
        if free_pages:
            lines.append("- pages: " + ", ".join(f"{p['name']} <{p['url']}>" for p in free_pages))
        return "\n".join(lines)
