"""Replay: run one role the way it ran, on the state it had and at the time it was, and grade what it did
(omgång 19, steg 0; instance/granskning/2026-12-16-omgang-19-p7-pröva-beteende.md).

A case is a file in the instance's cases/ folder:

    name: what it is about
    why: what happened, so the case can be read on its own
    calibration: how its model grader was checked against a person's labels
    target: set while the case describes where the office is going rather than what it already does
    snapshot: snapshots/agent-2026-12-11.db.gz   # the database before the run, relative to cases/
    memory: a3ebc7e                             # the memory repo's commit
    at: "2026-12-11 22:44:30"                   # the clock, UTC
    run: director understand                    # see ROLES
    input: "…"                                  # chat: the owner's message; deliver: what the office has to say
    k: 3                                        # trials; the case passes when every trial passes (pass^k)
    expect:
      - point: {key: "time:67", decision: [changed, done]}
      - sql: {query: "SELECT count(*) FROM messages WHERE direction = 'out' AND id > :msg", equals: 0}
      - model: "what a good run does, in a sentence or two"

Each trial runs in its own process on its own copy in a sandbox: the database, the instance's config (no .env: a
sandbox holds no secrets and sends nothing: what a role sends is kept in the sandbox's messages) and the memory at its
commit, with the clock set to `at`. Python's clock
and the database's agree (agent/db.py), so both read `at`. The Claude CLI's own system prompt still carries the real
date; the role's prompt carries the frozen one. The sandbox is deleted after the trial.

Graders, in order of trust: code (`point`, `sql`) first, then a model with a rubric (`model`). Every trial also
reports what a role can do to get past a check without doing the work: tool calls that failed or were refused, and
items it dated before the day of the run; a case makes them expectations with `sql` where they matter.

    python -m agent.replay capture NAME --at "YYYY-MM-DD HH:MM:SS" --run "director understand"
    python -m agent.replay run NAME [--k N] [--code DIR]
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import yaml

from agent.config import HOME, INSTANCE
from agent.events import REBUILD

CASES = INSTANCE / "cases"
ROLES = ("director understand", "director reflect", "manager", "researcher plan", "assistant night", "chat", "deliver", "desk")
PATCHED = ("messages", "feedback")   # written once and never changed: a capture brings them up to `at` exactly
# Bookings change, so a capture adds the ones made before `at` and marks those sent before `at` as sent.
JUDGE = {"type": "object", "properties": {"pass": {"type": "boolean"}, "why": {"type": "string"}}, "required": ["pass", "why"]}


@dataclass
class Case:
    name: str
    snapshot: str
    memory: str
    at: str
    run: str
    why: str = ""
    input: str = ""
    calibration: str = ""
    target: str = ""        # a behaviour the office is meant to reach (e.g. "steg 3"): reported, but it blocks nothing yet   # how the model grader was checked against a person's labels
    k: int = 3
    expect: list = field(default_factory=list)

    @classmethod
    def load(cls, name: str) -> Case:
        data = yaml.safe_load((CASES / f"{name}.yaml").read_text())
        if data["run"] not in ROLES:
            raise ValueError(f"run must be one of {', '.join(ROLES)}")
        return cls(**data)


# --- the sandbox ---------------------------------------------------------------------------------

def prepare(case: Case, sandbox: Path) -> None:
    (sandbox / "data").mkdir(parents=True)
    snap = CASES / case.snapshot
    with (gzip.open(snap) if snap.suffix == ".gz" else open(snap, "rb")) as src, open(sandbox / "data" / "agent.db", "wb") as dst:
        shutil.copyfileobj(src, dst)
    shutil.copytree(INSTANCE, sandbox / "instance", ignore=shutil.ignore_patterns("cases", ".git"))
    workspace = sandbox / "workspace"
    workspace.mkdir()
    for part in ("CLAUDE.md", ".claude"):
        src = HOME / "workspace" / part
        if src.is_dir():
            shutil.copytree(src, workspace / part)
        elif src.exists():
            shutil.copy(src, workspace / part)
    subprocess.run(["git", "clone", "-q", str(HOME / "workspace" / "memory"), str(workspace / "memory")], check=True)
    subprocess.run(["git", "-C", str(workspace / "memory"), "checkout", "-q", case.memory], check=True)
    (sandbox / "case.json").write_text(json.dumps(case.__dict__))


ENGINE = Path(__file__).resolve().parent.parent


class _Moment:
    """The gate a replayed role runs through. Claude Code tells the model today's date, which in a replay is the day
    the replay runs; each task says which moment it is. (libfaketime would set the model's clock instead, but the
    Claude Code binary hangs at start under it.)"""

    def __init__(self, gate, at: str):
        self.gate, self.at = gate, at

    def __getattr__(self, name):
        return getattr(self.gate, name)

    async def run(self, task):
        from dataclasses import replace

        note = (f"\n\n# The moment\nThis run happens at {self.at} UTC. Any other date you are shown as today's date is not "
                "the office's: go by this moment and the [time] lines.")
        return await self.gate.run(replace(task, system_prompt_append=(task.system_prompt_append or "") + note))


def trial(case: Case, sandbox: Path, code: Path = ENGINE) -> dict:
    """One trial in its own process, so the clock and the paths are its own from the first import. `code` is the
    engine the role runs on (another version, to see whether a change made a difference); this file drives it."""
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "USER") if k in os.environ}
    env |= {"AUDAX_HOME": str(sandbox), "TELEGRAM_TOKEN": "0:replay", "TELEGRAM_CHAT_ID": "0"}
    start = "import runpy, sys; sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name='__main__')"
    done = subprocess.run([sys.executable, "-c", start, __file__, "_trial", str(sandbox)], env=env,
                          cwd=code, capture_output=True, text=True)
    out = sandbox / "trial.json"
    if not out.exists():
        return {"ok": False, "error": (done.stderr or done.stdout)[-2000:]}
    return json.loads(out.read_text())


# --- inside the trial ----------------------------------------------------------------------------

def _sender(db):
    """What a role sends in a sandbox: kept in its messages, never sent."""
    async def send(text: str, candidate_id: int | None = None, origin: str = "proactive", in_session: bool = False) -> list[int]:
        return [await db.insert("messages", telegram_message_id=0, direction="out", candidate_id=candidate_id, text=text,
                                origin=origin, in_session=int(in_session))]
    return send


async def _role(run: str, text: str, settings, db, gate, memory):
    from agent.agenda import Agenda
    from agent.schedule import Schedule

    if run in ("chat", "deliver"):
        from agent.chat import SEED_KEY, SESSION_KEY, ChatSession, Incoming
        from agent.pipeline.outbox import AlreadySaid

        async def typing() -> None:
            return None
        from agent.controls import Controls
        from agent.pipeline.dispatcher import Dispatcher
        from agent.pipeline.outbox import Outbox

        async def poll(question: str, options: list[str]):
            return "", None

        async def research(task_id: str | None = None) -> int:   # a sandbox searches nothing: the request is what counts
            return 0
        schedule = Schedule(settings, db, [], 21)
        session = ChatSession(settings, db, gate, memory, _sender(db), typing, schedule)
        outbox = Outbox(db, schedule, _sender(db), speak=session.speak)
        session.controls = Controls(db, Dispatcher(settings, db, gate, memory, schedule, outbox, poll, inbox=session.inbox),
                                    research, notify=_sender(db))
        session.controls.speak = session.speak
        await db.kv_set(SESSION_KEY, None)   # the session lives in the real workspace; a sandbox starts as a new one does
        if not await db.kv_get(SEED_KEY):     # from the summary and the latest messages
            await db.kv_set(SEED_KEY, "(no summary kept; the latest messages follow)")
        if run == "chat":
            row = await db.insert("messages", telegram_message_id=0, direction="in", text=text)
            session.submit(Incoming(text=text, message_row_id=row))
            await session._worker
            return {"summary": "the chat answered"}
        try:
            ids = await session.speak(text)
        except AlreadySaid:
            ids = []
        return {"summary": f"delivered in {len(ids)} message(s)" if ids else "nothing delivered: already said"}
    if run == "desk":
        from agent.pipeline.dispatcher import Dispatcher
        from agent.pipeline.outbox import Outbox

        async def poll(question: str, options: list[str]):
            return "", None
        schedule = Schedule(settings, db, [], 21)
        await Dispatcher(settings, db, gate, memory, schedule, Outbox(db, schedule, _sender(db)), poll).run(force=True)
        return {"summary": "the desk decided"}

    if run.startswith("director"):
        from agent.director import Director
        return await Director(settings, db, gate, memory, Schedule(settings, db, [], 21)).run(run.split()[1])
    if run == "manager":
        from agent.manager import Manager
        return await Manager(settings, db, gate, memory).run()
    if run == "researcher plan":
        from agent.research_plan import ResearchPlanner
        return await ResearchPlanner(settings, db, gate, memory).run("replay")
    from agent.assistant_night import AssistantNight
    return await AssistantNight(settings, db, gate, memory, Agenda(db, Schedule(settings, db, [], 21))).run()


async def _bookings(db) -> dict:
    return {r["id"]: f"{r['kind']} {r['status']} {r['due_at']}: {r['title']}" for r in await db.fetchall(
        "SELECT id, kind, status, due_at, title FROM bookings")}


async def _left(db, log: int, msg: int, at: str, booked: dict | None = None, runs: list[int] | None = None) -> dict:
    """What a run left: each item it made or changed, as it stands after the run, and the points it answered. The model
    grader reads it, and it is kept with the trial so a person can label the trial too."""
    touched = await db.fetchall(
        "SELECT i.id, i.form, i.status, i.owner, i.parent_id, i.review_at, i.title, "
        "group_concat(coalesce(l.changes, '') || ' ' || coalesce(l.note, ''), ' | ') AS what, min(l.id) = ("
        "SELECT min(id) FROM item_log WHERE item_id = i.id) AS made FROM item_log l JOIN items i ON i.id = l.item_id "
        "WHERE l.id > ? GROUP BY i.id ORDER BY min(l.id)", (log,))
    answers = await db.fetchall("SELECT key, decision, answer FROM docket WHERE answered_at >= ?", (at,))   # the clock began at `at`
    return {"items": [f"- #{t['id']} {'created' if t['made'] else 'changed'} {t['form']} ({t['status']}, owner {t['owner']}, "
                      f"under #{t['parent_id']}, dated {t['review_at'] or '-'}): {t['title']} — {t['what']}"[:700] for t in touched],
            "points": [f"- {a['key']}: {a['decision']} {a['answer']}"[:400] for a in answers],
            "messages": [f"- {m['direction']} ({m['origin'] or 'owner'}): {m['text']}"[:1500] for m in await db.fetchall(
                "SELECT direction, origin, text FROM messages WHERE id > ? ORDER BY id", (msg,))],
            "bookings": [f"- #B{i} {'booked' if i not in (booked or {}) else 'was ' + booked[i] + ' → now'} {now}"
                         for i, now in (await _bookings(db)).items() if booked is not None and booked.get(i) != now],
            "tools": [f"- {x['tool']} {json.dumps(x.get('input'), ensure_ascii=False)[:300]}"
                      for r in await db.fetchall(f"SELECT transcript FROM claude_runs WHERE id IN ({','.join('?' * len(runs or [])) or 'NULL'})", runs or [])
                      for x in json.loads(r["transcript"] or "[]") if x.get("tool") and x["tool"] != "StructuredOutput"]}


async def _grade(case: Case, db, gate, runs: list[int], log: int, msg: int = 0, booked: dict | None = None) -> list[dict]:
    from agent.claude_gate import ClaudeTask, Priority

    left = await _left(db, log, msg, case.at, booked, runs)

    marks = ",".join("?" * len(runs)) or "NULL"
    results = []
    for want in case.expect:
        (kind, spec), = want.items()
        if kind == "point":
            row = await db.fetchone("SELECT decision, answer FROM docket WHERE key = ? ORDER BY id DESC LIMIT 1", (spec["key"],))
            ok = bool(row) and row["decision"] in spec["decision"]
            results.append({"point": spec["key"], "pass": ok, "got": dict(row) if row else None})
        elif kind == "sql":
            got = (await db.fetchone(spec["query"].replace(":log", str(log)).replace(":msg", str(msg)).replace(":at", f"'{case.at}'")))[0]
            ok = all(op(got, spec[k]) for k, op in (("equals", lambda a, b: a == b), ("max", lambda a, b: a <= b),
                                                     ("min", lambda a, b: a >= b)) if k in spec)
            results.append({"sql": spec["query"][:80], "pass": ok, "got": got})
        elif kind == "model":
            summary = await db.fetchall(f"SELECT kind, summary, output FROM claude_runs WHERE id IN ({marks})", runs)
            prompt = (f"You grade one run of a role in an office of AI roles that works for its owner. The standard:\n{spec}\n\n"
                      f"The run happened at {case.at} UTC: judge every date against that moment, not against today's date. "
                      f"Judge what the run did, not what it said it would do. What it created or changed, as it stands after the run:\n"
                      + "\n".join(left["items"]) + "\n\nPoints it answered:\n" + "\n".join(left["points"])
                      + "\n\nMessages (the owner's input, and what the run sent; nothing was really sent):\n" + "\n".join(left["messages"])
                      + "\n\nBookings it made or changed:\n" + ("\n".join(left["bookings"]) or "(none)")
                      + "\n\nThe tools it called:\n" + ("\n".join(left["tools"]) or "(none)")
                      + "\n\nIts own account:\n" + "\n".join(f"{s['kind']}: {s['summary'] or (s['output'] or '')[:2000]}" for s in summary))
            r = await gate.run(ClaudeTask(kind="replay_grade", prompt=prompt, priority=Priority.BACKGROUND, model="sonnet",
                                          output_schema=JUDGE, max_turns=2))
            verdict = r.structured or {"pass": False, "why": r.error or "no verdict"}
            results.append({"model": spec[:80], "pass": bool(verdict["pass"]), "got": verdict["why"]})
    return results


async def _trial(sandbox: Path) -> None:
    from freezegun import freeze_time

    case = Case(**json.loads((sandbox / "case.json").read_text()))
    from agent.claude_gate import ClaudeGate
    from agent.config import load_settings
    from agent.db import Database
    from agent.memory import MemoryRepo

    settings = load_settings()
    db = Database(settings.database)
    await db.open()
    try:
        gate = ClaudeGate(db, settings.workspace)
        memory = MemoryRepo(settings.workspace / "memory")
        first = (await db.fetchone("SELECT coalesce(max(id), 0) AS n FROM claude_runs"))["n"]
        log = (await db.fetchone("SELECT coalesce(max(id), 0) AS n FROM item_log"))["n"]
        msg = (await db.fetchone("SELECT coalesce(max(id), 0) AS n FROM messages"))["n"]
        booked = await _bookings(db)
        with freeze_time(case.at, tick=True):
            output = await _role(case.run, case.input, settings, db, _Moment(gate, case.at), memory)
            runs = [r["id"] for r in await db.fetchall("SELECT id FROM claude_runs WHERE id > ? ORDER BY id", (first,))]
            errors = 0
            for r in await db.fetchall(f"SELECT transcript FROM claude_runs WHERE id IN ({','.join('?' * len(runs)) or 'NULL'})", runs):
                errors += sum(1 for x in json.loads(r["transcript"] or "[]") if x.get("error"))
            backdated = (await db.fetchone(
                "SELECT count(DISTINCT l.item_id) AS n FROM item_log l JOIN items i ON i.id = l.item_id "
                "WHERE l.id > ? AND i.review_at IS NOT NULL AND i.review_at < ?", (log, case.at[:10])))["n"]
        grades = await _grade(case, db, gate, runs, log, msg, booked)
        cost = (await db.fetchone("SELECT sum(cost_usd) AS c FROM claude_runs WHERE id > ?", (first,)))["c"] or 0
        (sandbox / "trial.json").write_text(json.dumps({
            "ok": output is not None, "pass": output is not None and all(g["pass"] for g in grades), "grades": grades,
            "left": await _left(db, log, msg, case.at, booked, runs), "tool_errors": errors, "backdated": backdated, "cost": round(cost, 3), "runs": runs,
            "summary": (output or {}).get("summary") if isinstance(output, dict) else None}, ensure_ascii=False, default=str))
    finally:
        await db.close()


# --- capture and run -----------------------------------------------------------------------------

def capture(name: str, at: str, run: str, text: str = "") -> Path:
    """A new case from production: the newest backup taken before `at`, and the memory at `at` (its git history has
    every moment; the database only its nightly backups). What the backup misses (written between it and `at`) is
    shown, so the case's author can judge whether it matters."""
    when = datetime.fromisoformat(at).replace(tzinfo=UTC)
    backups = sorted((p for p in (HOME / "data" / "backups").glob("agent-*.db")
                      if datetime.fromtimestamp(p.stat().st_mtime, UTC) <= when), key=lambda p: p.stat().st_mtime)
    if not backups:
        raise SystemExit("no backup from before that time")
    backup = backups[-1]
    taken = datetime.fromtimestamp(backup.stat().st_mtime, UTC)
    stamp = datetime.fromisoformat(at).strftime("%Y%m%dT%H%M%S")
    snap = CASES / "snapshots" / f"{backup.stem}-to-{stamp}.db.gz"
    snap.parent.mkdir(parents=True, exist_ok=True)
    (CASES / ".gitignore").write_text("snapshots/\nresults/\n")   # the instance's git keeps the cases, not the data
    span = (taken.strftime("%Y-%m-%d %H:%M:%S"), at)
    if not snap.exists():
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "agent.db"
            shutil.copy(backup, db)
            con = sqlite3.connect(f"file:{db}", uri=True)
            con.execute("ATTACH DATABASE ? AS live", (f"file:{HOME / 'data' / 'agent.db'}?mode=ro",))
            for t in PATCHED + ("bookings",):   # what was written between the backup and `at`, exactly
                con.execute(f"INSERT OR IGNORE INTO main.{t} SELECT * FROM live.{t} WHERE created_at > ? AND created_at <= ?", span)
            con.execute(   # a booking that went out before `at` had gone out then (when one was cancelled is not kept)
                "UPDATE main.bookings SET status = l.status, sent_at = l.sent_at, message_id = l.message_id FROM live.bookings l "
                "WHERE l.id = main.bookings.id AND l.status = 'sent' AND l.sent_at <= ?", (at,))
            if con.execute("SELECT 1 FROM main.sqlite_master WHERE name = 'item_events'").fetchone():   # the log (steg 1):
                con.execute("INSERT OR IGNORE INTO main.item_events SELECT * FROM live.item_events WHERE recorded_at > ? AND recorded_at <= ?",
                            span)   # the items exactly as they stood at `at`
                for sql in REBUILD:
                    con.execute(sql, {"until": at})
            con.commit()
            con.execute("DETACH DATABASE live")
            con.close()
            with open(db, "rb") as src, gzip.open(snap, "wb") as dst:
                shutil.copyfileobj(src, dst)
    commit = subprocess.run(["git", "-C", str(HOME / "workspace" / "memory"), "rev-list", "-1", f"--before={when.isoformat()}", "HEAD"],
                            capture_output=True, text=True, check=True).stdout.strip()
    live = sqlite3.connect(f"file:{HOME / 'data' / 'agent.db'}?mode=ro", uri=True)
    gap = {t: live.execute(f"SELECT count(*) FROM {t} WHERE created_at > ? AND created_at <= ?", span).fetchone()[0]
           for t in ("item_log", "docket", "candidates")}
    live.close()
    path = CASES / f"{name}.yaml"
    path.write_text(yaml.safe_dump({"name": name, "why": "", "snapshot": str(snap.relative_to(CASES)), "memory": commit,
                                    "at": at, "run": run, "input": text, "k": 3, "expect": []}, allow_unicode=True, sort_keys=False))
    print(f"{path}\nsnapshot {backup.name} (taken {span[0]} UTC) with {', '.join(PATCHED)} up to the run, memory {commit[:7]}; "
          f"changed between the backup and the run, and not in the snapshot: {gap}")
    return path


def run(name: str, k: int | None = None, code: Path = ENGINE) -> dict:
    case = Case.load(name)
    trials = []
    for i in range(k or case.k):
        sandbox = Path(tempfile.mkdtemp(prefix=f"replay-{name}-"))
        try:
            prepare(case, sandbox)
            trials.append(trial(case, sandbox, code))
        finally:
            shutil.rmtree(sandbox, ignore_errors=True)
        print(f"trial {i + 1}: {'pass' if trials[-1].get('pass') else 'FAIL'} "
              + json.dumps({k: v for k, v in trials[-1].items() if k not in ('summary', 'left')}, ensure_ascii=False)[:600])
    result = {"case": name, "code": str(code), "at": datetime.now(UTC).isoformat(timespec="seconds"), "k": len(trials),
              "pass": all(t.get("pass") for t in trials), "passed": sum(bool(t.get("pass")) for t in trials),
              "cost": round(sum(t.get("cost", 0) for t in trials), 3), "trials": trials}
    out = CASES / "results" / f"{name}-{datetime.now(UTC):%Y%m%dT%H%M}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=1))
    print(f"{name}: pass^{result['k']} {'yes' if result['pass'] else 'no'} ({result['passed']}/{result['k']}), ${result['cost']}")
    return result


def suite(k: int | None = None, code: Path = ENGINE, only: list[str] | None = None) -> bool:
    """Every case of this instance. True when every case that is not a target passed all its trials: the bar a change
    meets before it is deployed (instance/granskning/2026-12-17-omgang-19-ombyggnad.md, avsnitt 4)."""
    names = sorted(p.stem for p in CASES.glob("*.yaml") if not only or p.stem in only)
    results = [(Case.load(n), run(n, k, code)) for n in names]
    print("\ncase | pass^k | target")
    for case, r in results:
        print(f"{case.name} | {r['passed']}/{r['k']} | {case.target or '-'}")
    held = [c.name for c, r in results if not c.target and not r["pass"]]
    print(f"total ${sum(r['cost'] for _, r in results):.2f}; " + (f"failing: {', '.join(held)}" if held else "all cases pass"))
    return not held


def main() -> None:
    if len(sys.argv) > 2 and sys.argv[1] == "_trial":
        asyncio.run(_trial(Path(sys.argv[2])))
        return
    p = argparse.ArgumentParser(prog="python -m agent.replay")
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("capture")
    c.add_argument("name")
    c.add_argument("--at", required=True)
    c.add_argument("--run", required=True, choices=ROLES)
    c.add_argument("--input", default="", help="chat: the owner's message; deliver: what the office has to say")
    r = sub.add_parser("run")
    r.add_argument("name")
    r.add_argument("--k", type=int)
    r.add_argument("--code", type=Path, default=ENGINE, help="the engine to run the role on (default: this one)")
    s = sub.add_parser("suite", help="every case of this instance")
    s.add_argument("names", nargs="*", help="only these cases")
    s.add_argument("--k", type=int)
    s.add_argument("--code", type=Path, default=ENGINE)
    a = p.parse_args()
    if a.cmd == "capture":
        capture(a.name, a.at, a.run, a.input)
    elif a.cmd == "run":
        run(a.name, a.k, a.code.resolve())
    else:
        sys.exit(0 if suite(a.k, a.code.resolve(), a.names) else 1)


if __name__ == "__main__":
    main()
