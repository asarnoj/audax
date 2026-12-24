"""Entry point: `uv run python -m agent.main`."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import signal
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from agent.budget import Budget
from agent.builder import Builder
from agent.claude_gate import ClaudeGate, Priority
from agent.controls import Controls
from agent.config import assert_subscription_auth, ensure_instance, ensure_workspace, instance_config, load_settings
from agent.director import Director
from agent.inspect import LOG_PROBLEM, Inspector
from agent.prompts import prompt, set_owner
from agent.web import WebReader
from agent.calendar_write import build_writer
from agent.canvas import CanvasReader
from agent.health import HealthReader
from agent.mail import MailReader
from agent.windows import GitHubReader, all_windows
from agent.db import Database
from agent.manager import Manager
from agent.memory import MemoryRepo
from agent.posts import Posts, tell_once
from agent.pipeline.dispatcher import Dispatcher
from agent.pipeline.ingest import Ingest
from agent.sources.pages import claude_extractor
from agent.pipeline.outbox import Outbox, add_candidate, reopen_shelf
from agent.pipeline.triage import Triage
from agent.reload import ConfigWatcher
from agent.research import Researcher, load_research
from agent.research_plan import ResearchPlanner
from agent.assistant_night import AssistantNight
from agent import audit, baseline, events, heldback, outcomes
from agent import tasks as queue
from agent.night import Night
from agent import site
from agent.config import INSTANCE
from agent.office import Office
from agent import assumptions, opportunities, questions, threads
from agent.due import Calendar, follower, starter
from agent.beliefs import owner_is_new, write_practice, write_profile
from agent.items import Items
from agent import routines
from agent.schedule import Schedule, describe_change, utc_iso
from agent.sources.calendar import build_sources, load_calendar_configs
from agent.telegram_bot import TelegramBot
from agent.training import Training

log = logging.getLogger("agent")


NOTIFICATION_NOTE = (
    "Från 9 nov (omgång 12) gäller: ett meddelande är en notis som ägaren läser när det passar, så stunden betyder lite och "
    "innehållet mest. Pass i schemat håller inte längre tillbaka något, och frågorna om vilka pass som gäller är borttagna; "
    "bara nattron och ägarens egna ord binder. Policyn ska inte ha tak eller antal (antal finns i liggaren och i din "
    "förståelse av inställningarna), och en innehållsmiss hör till Director, inte till tempot. Din nuvarande policy "
    "skrevs före detta.")


async def move_open_questions(memory: MemoryRepo, posts: Posts) -> None:
    """open-questions.md is replaced by the internal mail (docs/MODEL.md): its content goes to Director, once."""
    path = memory.path / "open-questions.md"
    if not path.exists():
        return
    text = re.sub(r"<!--.*?-->", "", path.read_text(), flags=re.DOTALL)
    lines = [ln for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]
    if lines:
        await posts.send("assistant", "director", "note", "Luckor i förståelsen som tidigare låg i open-questions.md:\n" + "\n".join(lines))
    path.unlink()
    await memory.commit_if_changed("open-questions.md flyttad till postgången")
    log.info("moved open-questions.md to Director's inbox (%d lines)", len(lines))


async def move_search_maps(memory: MemoryRepo) -> None:
    """The search maps are Researcher's notebook now (docs/MODEL.md): direction/search/ moves to research/maps/, once."""
    old = memory.path / "direction" / "search"
    if not old.exists():
        return
    new = memory.path / "research" / "maps"
    new.mkdir(parents=True, exist_ok=True)
    for f in old.glob("*.md"):
        f.rename(new / f.name)
    old.rmdir()
    await memory.commit_if_changed("sökkartorna flyttade till Researcher (research/maps)")
    log.info("moved the search maps to research/maps")


async def run() -> None:
    if created := ensure_instance():
        log.info("created instance config from examples: %s", ", ".join(created))
    settings = load_settings()
    assert_subscription_auth()
    set_owner(settings.owner)
    if not settings.telegram_token:
        raise SystemExit("TELEGRAM_TOKEN saknas i .env")
    settings.workspace.mkdir(parents=True, exist_ok=True)   # a new home has none yet (25 Oct: a friend's first start)
    (settings.workspace / "CLAUDE.md").write_text(prompt("claude_md"))  # personalized agent instructions
    db = Database(settings.database)
    await db.open()
    try:
        await serve(settings, db)
    finally:   # an open connection keeps the process alive after a crash, and systemd never restarts it
        await db.close()   # (22 Nov: no network at boot, the bot failed to start, all three instances hung a day)


async def serve(settings, db: Database) -> None:
    from agent import trail

    trail.attach(db)   # the office's event log (agent/trail.py)
    # A run cut off by a restart never finished: say so, rather than leaving it looking like it is still running.
    await db.execute("UPDATE claude_runs SET is_error = 1, error = 'interrupted', finished_at = created_at WHERE finished_at IS NULL")

    budget = Budget(db, settings)
    gate = ClaudeGate(db, settings.workspace, budget=budget)  # the background lane: roles queue here, one run at a time
    # The conversation lane never waits for background work; a guest's conversation counts against its cap too.
    chat_gate = ClaudeGate(db, settings.workspace, quota=gate.quota, budget=budget if settings.budget.cap_usd_week else None)
    memory = MemoryRepo(settings.workspace / "memory")
    if made := ensure_workspace(settings.workspace):   # a new home's memory, from the templates
        log.info("created the workspace: %s", ", ".join(made))

    async def profile_watch(db_, item) -> None:   # the profile is a view of the beliefs (agent/beliefs.py)
        if item["form"] == "belief":
            await write_profile(db_, memory.path, settings.owner or "ägaren", settings.timezone)
            await write_practice(db_, memory.path)   # and lardomar.md of the practice beliefs (omgång 13)

    Items.watchers.append(profile_watch)
    # Watched sources and missions are routines (agent/routines.py): moved from the files once, kept in memory, and
    # what runs follows when one changes.
    await routines.import_files(db)
    await routines.import_queries(db)
    await routines.refresh(db)
    Items.watchers.append(routines.watch)
    Items.watchers.append(follower(settings.timezone))   # a promise that waited for something is due when it is done
    await assumptions.ensure(db, settings)   # what the system takes for granted is a belief too (quiet hours …)
    for ended in await assumptions.end_trials(db):   # omgång 11: the evidence is kept per contact instead
        log.info("trial ended: %s", ended)
    if pid := await assumptions.tell_trials_ended(db):
        log.info("told Manager the trials ended: #P%s", pid)
    if pid := await tell_once(db, "omgang12.notification", "manager", NOTIFICATION_NOTE):
        log.info("told Manager a message is a notification now: #P%s", pid)
    if n := await reopen_shelf(db, "omgang12", "Tillbaka från hyllan för en ny bedömning (9 nov): sparades under den gamla "
                               "försiktigheten. Är det fortfarande bra och aktuellt, skicka det, gärna samlat; annars släpp det."):
        log.info("the shelf: %d thing(s) back to the desk to be judged again", n)
    await assumptions.apply(db, settings)
    Items.watchers.append(assumptions.watcher(settings))
    Items.watchers.append(questions.route)
    Items.watchers.append(threads.watcher(settings.timezone))   # a change in a followed thing is news for its followers   # a question to the world becomes a step; a step or experiment answers its question
    Items.watchers.append(opportunities.follow)   # what the owner goes for keeps its opportunity's link and dates
    Items.watchers.append(starter(lambda role, why: wake(role, why)))   # a research step is done now, not on its date (wake is set below)
    from agent import points

    Items.watchers.extend(points.WATCHERS)   # the owner's words changed, something closed, a field within size again (omgång 16)
    if not await db.kv_get("omgang16.seeded"):
        await db.kv_set("omgang16.seeded", datetime.now().isoformat())
        log.info("points: the owner's words of the last week set beside the work (%d)", await points.seed_aging(db))
    if not await db.kv_get("omgang16.seeded_b"):   # and beside the roles' own interpretations, over two weeks
        await db.kv_set("omgang16.seeded_b", datetime.now().isoformat())
        log.info("points: the owner's words of the last two weeks set beside work and interpretations (%d)", await points.seed_aging(db, days=14))
    if await write_profile(db, memory.path, settings.owner or "ägaren", settings.timezone):
        await memory.commit_if_changed("profilen skriven ur uppfattningarna")
    if await write_practice(db, memory.path):   # the lessons were lines; now they are practice beliefs (omgång 13)
        await memory.commit_if_changed("lärdomarna blev praxis (uppfattningar)")
    cal_configs, cal_options = load_calendar_configs()
    schedule = Schedule(settings, db, build_sources(cal_configs, settings.timezone), cal_options.get("window_days", 21))
    bot = TelegramBot(settings, db, chat_gate, memory, schedule)
    await move_open_questions(memory, Posts(db))
    await move_search_maps(memory)
    outbox = Outbox(db, schedule, bot.send)
    await outbox.recover()  # deliveries interrupted by a crash or restart
    manager = Manager(settings, db, gate, memory)
    outbox.speak = bot.chat.speak  # one voice: the chat session writes proactive messages too
    dispatcher = Dispatcher(settings, db, gate, memory, schedule, outbox, bot.send_poll, manager, bot.send_proposal, bot.chat.inbox)
    manager.agenda = dispatcher.agenda  # Manager owns the schedule; its desk (the dispatcher) fills it during the day
    bot.manager = manager
    triage = Triage(settings, db, gate, memory)
    researcher = Researcher(settings, db, gate, memory)

    async def sync_calendars() -> None:
        changes = await schedule.sync()
        for change in changes:
            await add_candidate(
                db,
                kind="schedule_change",
                title=change.summary,
                body=describe_change(change),
                features={"relevance": "high", "actionability": "medium", "latest_why": "innan det som ändrats börjar"},
                expires_at=utc_iso(change.start),
                latest_useful=utc_iso(change.start),
            )
        await dispatcher.run(force=bool(changes))

    async def research_tick(task_id: str | None = None) -> int:
        """One research task per tick, so research never hogs Claude for long stretches.

        With task_id (from /sok) that task runs now regardless of schedule. Returns new findings."""
        if task_id is None and schedule.settings.quiet_hours.contains(schedule.now().time()):
            return 0  # research at night would only queue up for the morning; run it during the day
        deep = False
        if task_id is not None:
            tasks = [t for t in load_research() if t.id == task_id]
        else:
            tasks = (await researcher.due())[:1]
            if not tasks and (d := await researcher.due_deep()):  # nothing routine due: a wide sweep Researcher asked for
                tasks, deep = [d], True
        found = 0
        for t in tasks:
            found += await researcher.run(t, deep=deep)
        if await triage.run():
            await dispatcher.run(force=True)
        return found

    controls = Controls(db, dispatcher, research_tick, notify=bot.send)
    controls.budget = budget
    bot.controls = controls
    controls.speak = bot.chat.speak  # results the owner asked for come in the one voice
    bot.chat.controls = controls
    builder = None
    if settings.builder:   # changing the engine is the host's alone: off in a friend's instance
        builder = Builder(settings, db, ClaudeGate(db, settings.workspace, quota=gate.quota), on_ready=bot.send_change, notify=bot.send)
    bot.builder = builder
    bot.chat.builder = builder

    director = Director(settings, db, gate, memory, schedule)
    mail = MailReader(tz=settings.timezone) if MailReader.configured() else None  # read-only; Manager never gets it
    director.windows = all_windows  # GitHub; the Director adds mail itself, in the daily review only
    director.mail = bot.chat.mail = mail
    director.canvas = bot.chat.canvas = CanvasReader(tz=settings.timezone) if CanvasReader.configured() else None  # read-only
    if HealthReader.configured():   # health data: the chat alone, when the owner asks (docs/TRAINING.md)
        bot.chat.training = Training(db, HealthReader(), settings.timezone)
    bot.chat.calendar_writer = build_writer(cal_configs, cal_options, db, settings.timezone)  # its own calendar only
    if os.getenv("GITHUB_USER") or os.getenv("GITHUB_TOKEN"):
        director.github = bot.chat.github = GitHubReader()
    web = WebReader(db, github=director.github)
    director.web = bot.chat.web = researcher.web = web
    planner = ResearchPlanner(settings, db, gate, memory)  # Researcher's slow task
    planner.web = web
    dispatcher.web = web   # the check of an unclear finding (agent/checks.py)

    def start_mission(mission_id: str) -> None:
        scheduler.add_job(research_tick, "date", run_date=datetime.now() + timedelta(seconds=10), args=[mission_id],
                          id=f"mission_{mission_id}", replace_existing=True)

    planner.start_mission = start_mission

    # Efterlysningar (agent/wanted.py): what the owner asked to have looked for, investigated before it is watched.
    from agent import wanted as wanted_mod

    seeker = wanted_mod.Wanted(settings, db, gate, memory)
    seeker.web = web

    async def found_wanted() -> None:
        if await triage.run():
            await dispatcher.run(force=True)

    seeker.on_found = found_wanted

    async def wanted_tick() -> None:
        await seeker.tick()

    def start_wanted() -> None:
        scheduler.add_job(wanted_tick, "date", run_date=datetime.now() + timedelta(seconds=10), id="wanted_now", replace_existing=True)

    wanted_mod.starter = start_wanted
    for made in await wanted_mod.migrate(db):
        log.info("efterlysning: %s", made)

    # The internal mail wakes a role when a post from a chain that began with the owner asks for it (agent/posts.py).
    # Coalesced (one queued run per role) and spaced (at most every 30 min), so a chatty day can't flood them.
    last_wake: dict[str, datetime] = {}
    night: Night | None = None   # set below; a role whose night step is still to come waits for it
    deferred: dict[str, str] = {}   # why a role was to be woken, for its night step

    def wake(role: str, reason: str = "the owner's words") -> None:
        runs = {"director": (director.run, ["understand"]), "manager": (manager.run, []), "researcher": (planner.run, [reason])}
        if role not in runs:
            return  # other roles read their inbox at their next run
        if night is not None and night.coming(role, datetime.now(ZoneInfo(settings.timezone))):
            deferred[role] = "; ".join(filter(None, [deferred.get(role), reason]))
            log.info("%s's night step is still to come tonight; it takes this along: %s", role, reason)
            return
        if role in last_wake and datetime.now() - last_wake[role] < timedelta(minutes=30):
            return  # the pending posts are picked up by the next run anyway
        last_wake[role] = datetime.now()
        job, args = runs[role]
        scheduler.add_job(job, "date", run_date=datetime.now() + timedelta(seconds=20), args=args, id=f"{role}_now", replace_existing=True)
        log.info("woke %s: %s", role, reason)

    Posts.waker = wake

    async def process_new_events() -> None:
        if await triage.run():
            await dispatcher.run(force=True)

    ingest = Ingest(db, process_new_events, extract=claude_extractor(gate, settings.models.triage))
    routines.on_streams_changed.append(ingest.restart_streams)   # a watch added, paused or retuned runs as it now is

    async def reload_settings() -> None:
        fresh = load_settings()
        for name in type(settings).model_fields:  # update in place: every component holds this object
            setattr(settings, name, getattr(fresh, name))
        await assumptions.apply(db, settings)   # the experience's settings are beliefs, not the file's starting values

    async def reload_sources() -> None:
        configs, _ = load_calendar_configs()
        schedule.set_sources(build_sources(configs, settings.timezone))
        await ingest.restart_streams()

    watcher = ConfigWatcher()
    watcher.watch(instance_config("settings.yaml"), reload_settings)
    watcher.watch(instance_config("sources.yaml"), reload_sources)

    # Run missed jobs late instead of skipping them (laptop sleep, slow Pi); coalesce repeats into one.
    scheduler = AsyncIOScheduler(timezone=settings.timezone, job_defaults={"misfire_grace_time": None, "coalesce": True})
    scheduler.add_job(sync_calendars, "interval", minutes=cal_options.get("poll_minutes", 30), next_run_time=datetime.now(),
                      id="calendar_sync", max_instances=1, coalesce=True)
    scheduler.add_job(dispatcher.tick, "interval", minutes=1, id="schedule", max_instances=1, coalesce=True)  # Python delivers what is due
    inspector = Inspector(db, settings.timezone)

    async def health_watch() -> None:
        """Silence must never mean broken: a state that is wrong (Claude failing, the quota out) is reported once per half
        day while it lasts; a fault the chat reported is one event, reported once. Nothing at night: the owner can do
        nothing about it then, and the night binds (11 Nov: the same report came again at 05:25, fixed the evening before)."""
        if settings.quiet_hours.contains(schedule.now().time()):
            return   # it waits for the morning; the check runs every half hour
        alarms = []
        for problem in await inspector.health(reported=False):
            if problem.startswith(LOG_PROBLEM) and not settings.builder:
                continue   # the engine's own fault: the host's to see (./deploy/audax), not a guest's
            if problem.startswith("Ingen lyckad Claude-körning") and gate.paused_until(Priority.RESEARCH) is not None:
                continue   # the quota is paused: that is known and shown under /data/, not a fault
            key = "health.alerted." + problem.split("(")[0].strip()[:60]
            last = await db.kv_get(key)
            if last and datetime.fromisoformat(last) > datetime.now() - timedelta(hours=12):
                continue
            await db.kv_set(key, datetime.now().isoformat())
            alarms.append(problem)
        for r in await inspector.reported():
            key = f"health.reported.{r['id']}"
            if await db.kv_get(key):
                continue
            await db.kv_set(key, datetime.now().isoformat())
            alarms.append(inspector.report_line(r))
        from agent import points as _points

        await _points.resolved_problems(db)   # a fixed fault asks what was learned (omgång 16)
        for problem in alarms:
            if settings.builder:   # the host's own instance: the owner maintains it
                await bot.send(f"Något fungerar inte som det ska: {problem}", origin="command")
            log.warning("health: %s", problem)   # a guest's is for the host (deploy/audax friends), not for the guest (3 Nov)

    scheduler.add_job(health_watch, "interval", minutes=30, id="health", max_instances=1)

    async def follow_settings() -> None:
        """The settings and what binds, read again now and then besides when an item changes (agent/assumptions.py)."""
        await assumptions.apply(db, settings)

    scheduler.add_job(follow_settings, "interval", minutes=10, id="settings", max_instances=1, coalesce=True)

    # The calendar (agent/due.py): wakes the owner of a step, an experiment or a question when its date comes.
    async def quiet_now() -> bool:
        return settings.quiet_hours.contains(datetime.now(ZoneInfo(settings.timezone)).time()) or bool(await dispatcher.silenced_until())

    async def to_desk() -> None:
        await dispatcher.run(force=True)

    calendar = Calendar(db, settings.timezone, wake=wake, speak=bot.chat.speak, quiet=quiet_now, desk=to_desk)
    scheduler.add_job(calendar.tick, "interval", minutes=5, next_run_time=datetime.now() + timedelta(minutes=1), id="calendar",
                      max_instances=1, coalesce=True)
    # The conversation's window (agent/chat.py): a big, quiet conversation is folded into its summary.
    scheduler.add_job(bot.chat.tidy, "interval", minutes=10, id="chat_window", max_instances=1, coalesce=True)

    async def snapshot() -> None:
        """Heartbeat + the scheduler's own view of its jobs, for `audax jobs` (inspection runs in another process)."""
        jobs = [
            {"id": j.id, "next": j.next_run_time.isoformat() if j.next_run_time else None, "trigger": str(j.trigger)}
            for j in scheduler.get_jobs()
        ]
        await db.kv_set("engine.snapshot", {"at": datetime.now().astimezone().isoformat(), "pid": os.getpid(), "jobs": jobs})

    scheduler.add_job(snapshot, "interval", minutes=5, next_run_time=datetime.now() + timedelta(seconds=30), id="snapshot")
    # The night sweep (agent/night.py): the slow tasks in order, starting when the owner usually sleeps.
    night_pass = AssistantNight(settings, db, gate, memory, dispatcher.agenda)

    async def assistant_step() -> bool:
        return await night_pass.run() is not None

    async def director_step() -> bool:
        deferred.pop("director", None)
        if await db.kv_get("night.force_reflect"):   # deploy/audax night reflect
            await db.kv_set("night.force_reflect", None)
            return await director.run("reflect") is not None
        # The review every night; on reflection nights the reflection after it, on the picture the review just made
        # current. A reflection that can't run (the budget holds heavy work) waits for the next night, not the review.
        if await director.run("understand") is None:
            return False
        if await director.reflection_due():   # as often as Director's own routine says (layer 2)
            try:
                await director.run("reflect")
            except Exception:   # the review is done: a failed reflection must not run it again
                log.exception("director reflection failed; it is due again next night")
        return True

    async def researcher_step() -> bool:
        if await db.kv_get("night.force_researcher"):   # a replay of the night (agent/night.py)
            await db.kv_set("night.force_researcher", None)
            return await planner.run("a replay of last night") is not None
        reason = deferred.get("researcher") or await planner.due()   # a wake that waited for the sweep counts
        if reason is None or await planner.run(reason) is not None:
            deferred.pop("researcher", None)
            return True
        return False

    async def manager_step() -> bool:
        deferred.pop("manager", None)
        return await manager.run() is not None

    async def audit_step() -> bool:   # once a week: what contradicts itself or has passed becomes points (agent/audit.py)
        forced = bool(await db.kv_get("night.force_audit"))   # deploy/audax night audit
        await db.kv_set("night.force_audit", None)
        return await audit.run(db, gate, settings, settings.owner or "ägaren", datetime.now(ZoneInfo(settings.timezone)), forced)

    async def outcomes_step() -> bool:   # how the contacts landed, in shadow (agent/outcomes.py, omgång 19 steg 0)
        await outcomes.grade(db, gate)
        await baseline.keep(db)   # once a week, after the night's grading
        return True

    async def log_step() -> bool:   # the rows against their log (agent/events.py, omgång 19 steg 1)
        await events.verify(db)
        await heldback.run(db)   # nothing ordered or dated held back (omgång 19 steg 3)
        await queue.actual(db)   # what the roles read tonight, beside what the queue would have run (omgång 19 steg 4)
        return True

    async def queue_step() -> bool:   # what the queue would run tonight, before the roles (agent/tasks.py, omgång 19 steg 4, shadow)
        await queue.shadow(db, settings.workspace / "memory")
        return True

    night = Night(
        settings, db,
        [("queue", queue_step), ("assistant", assistant_step), ("director", director_step), ("researcher", researcher_step), ("manager", manager_step),
         ("audit", audit_step), ("outcomes", outcomes_step), ("log", log_step)],
        paused=lambda: gate.paused_until(Priority.MANAGER) is not None,
        held_since=lambda t: gate.last_hold >= t,
    )

    async def night_tick() -> None:
        await night.tick(datetime.now(ZoneInfo(settings.timezone)))

    scheduler.add_job(night_tick, "interval", minutes=10, id="night", max_instances=1, coalesce=True)
    scheduler.add_job(db.backup, "cron", hour=3, minute=15, args=[settings.database.parent / "backups"], id="backup")
    scheduler.add_job(research_tick, "interval", minutes=30, next_run_time=datetime.now() + timedelta(minutes=2),
                      id="research", max_instances=1, coalesce=True)
    scheduler.add_job(wanted_tick, "interval", minutes=15, next_run_time=datetime.now() + timedelta(minutes=3),
                      id="wanted", max_instances=1, coalesce=True)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    await bot.start()
    if settings.telegram_chat_id is None:   # nobody to work for yet (a friend's instance before the invite): only /start answers
        log.info("waiting for the owner to open the invite; nothing else runs")
        await stop.wait()   # a stop is still heard (14 Nov: waiting on an event nobody set, every restart timed out and was killed)
        log.info("shutting down (never bound)")
        await bot.stop()
        return
    if settings.telegram_chat_id and await owner_is_new(db) and not await db.kv_get("onboarding.started"):
        await db.kv_set("onboarding.started", datetime.now().isoformat())   # a new owner who just joined: get to know them
        await bot.chat.start_interview()
    scheduler.start()
    await ingest.start()
    if builder is not None:
        await builder.on_startup()
    watcher.start()
    web_site = None
    if settings.site.enabled:
        office = Office(db, memory.path, settings.timezone, status=gate.status, budget=budget)
        app = site.build_app(db, office, {"memory": memory.path, "config": INSTANCE / "config"})
        web_site = site.start(app, settings.site.host, settings.site.port)
        log.info("office page on http://%s:%d", settings.site.host, settings.site.port)
    log.info("agent running")
    try:
        await stop.wait()
    finally:
        log.info("shutting down")
        if web_site:
            web_site[1].should_exit = True
            await asyncio.gather(web_site[0], return_exceptions=True)
        await watcher.stop()
        await ingest.stop()
        scheduler.shutdown(wait=False)
        await bot.stop()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run())


if __name__ == "__main__":
    main()
