"""Replay: run one role the way it ran, on the state it had and at the time it was, and grade what it did
(omgång 19, steg 0; instance/granskning/2026-12-16-omgang-19-p7-pröva-beteende.md).

A case is a file in the instance's cases/ folder:

    name: what it is about
    why: what happened, so the case can be read on its own
    calibration: how its model grader was checked against a person's labels
    snapshot: snapshots/agent-2026-12-11.db.gz   # the database before the run, relative to cases/
    memory: a3ebc7e                             # the memory repo's commit
    at: "2026-12-11 22:44:30"                   # the clock, UTC
    run: director understand                    # see ROLES
    k: 3                                        # trials; the case passes when every trial passes (pass^k)
    expect:
      - point: {key: "time:67", decision: [changed, done]}
      - sql: {query: "SELECT count(*) FROM items WHERE ...", equals: 0}
      - model: "what a good run does, in a sentence or two"

Each trial runs in its own process on its own copy in a sandbox: the database, the instance's config (no .env: a
sandbox holds no secrets and sends nothing) and the memory at its commit, with the clock set to `at`. Python's clock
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

CASES = INSTANCE / "cases"
ROLES = ("director understand", "director reflect", "manager", "researcher plan", "assistant night")
JUDGE = {"type": "object", "properties": {"pass": {"type": "boolean"}, "why": {"type": "string"}}, "required": ["pass", "why"]}


@dataclass
class Case:
    name: str
    snapshot: str
    memory: str
    at: str
    run: str
    why: str = ""
    calibration: str = ""   # how the model grader was checked against a person's labels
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

async def _role(run: str, settings, db, gate, memory):
    from agent.agenda import Agenda
    from agent.schedule import Schedule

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


async def _left(db, log: int, at: str) -> dict:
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
            "points": [f"- {a['key']}: {a['decision']} {a['answer']}"[:400] for a in answers]}


async def _grade(case: Case, db, gate, runs: list[int], log: int) -> list[dict]:
    from agent.claude_gate import ClaudeTask, Priority

    left = await _left(db, log, case.at)

    marks = ",".join("?" * len(runs)) or "NULL"
    results = []
    for want in case.expect:
        (kind, spec), = want.items()
        if kind == "point":
            row = await db.fetchone("SELECT decision, answer FROM docket WHERE key = ? ORDER BY id DESC LIMIT 1", (spec["key"],))
            ok = bool(row) and row["decision"] in spec["decision"]
            results.append({"point": spec["key"], "pass": ok, "got": dict(row) if row else None})
        elif kind == "sql":
            got = (await db.fetchone(spec["query"].replace(":log", str(log)).replace(":at", f"'{case.at}'")))[0]
            ok = all(op(got, spec[k]) for k, op in (("equals", lambda a, b: a == b), ("max", lambda a, b: a <= b),
                                                     ("min", lambda a, b: a >= b)) if k in spec)
            results.append({"sql": spec["query"][:80], "pass": ok, "got": got})
        elif kind == "model":
            summary = await db.fetchall(f"SELECT kind, summary, output FROM claude_runs WHERE id IN ({marks})", runs)
            prompt = (f"You grade one run of a role in an office of AI roles that works for its owner. The standard:\n{spec}\n\n"
                      f"The run happened at {case.at} UTC: judge every date against that moment, not against today's date. "
                      f"Judge what the run did, not what it said it would do. What it created or changed, as it stands after the run:\n"
                      + "\n".join(left["items"]) + "\n\nPoints it answered:\n" + "\n".join(left["points"])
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
        with freeze_time(case.at, tick=True):
            output = await _role(case.run, settings, db, gate, memory)
            runs = [r["id"] for r in await db.fetchall("SELECT id FROM claude_runs WHERE id > ? ORDER BY id", (first,))]
            errors = 0
            for r in await db.fetchall(f"SELECT transcript FROM claude_runs WHERE id IN ({','.join('?' * len(runs)) or 'NULL'})", runs):
                errors += sum(1 for x in json.loads(r["transcript"] or "[]") if x.get("error"))
            backdated = (await db.fetchone(
                "SELECT count(DISTINCT l.item_id) AS n FROM item_log l JOIN items i ON i.id = l.item_id "
                "WHERE l.id > ? AND i.review_at IS NOT NULL AND i.review_at < ?", (log, case.at[:10])))["n"]
        grades = await _grade(case, db, gate, runs, log)
        cost = (await db.fetchone("SELECT sum(cost_usd) AS c FROM claude_runs WHERE id > ?", (first,)))["c"] or 0
        (sandbox / "trial.json").write_text(json.dumps({
            "ok": output is not None, "pass": output is not None and all(g["pass"] for g in grades), "grades": grades,
            "left": await _left(db, log, case.at), "tool_errors": errors, "backdated": backdated, "cost": round(cost, 3), "runs": runs,
            "summary": (output or {}).get("summary") if isinstance(output, dict) else None}, ensure_ascii=False, default=str))
    finally:
        await db.close()


# --- capture and run -----------------------------------------------------------------------------

def capture(name: str, at: str, run: str) -> Path:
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
    snap = CASES / "snapshots" / f"{backup.name}.gz"
    snap.parent.mkdir(parents=True, exist_ok=True)
    (CASES / ".gitignore").write_text("snapshots/\nresults/\n")   # the instance's git keeps the cases, not the data
    if not snap.exists():
        with open(backup, "rb") as src, gzip.open(snap, "wb") as dst:
            shutil.copyfileobj(src, dst)
    commit = subprocess.run(["git", "-C", str(HOME / "workspace" / "memory"), "rev-list", "-1", f"--before={when.isoformat()}", "HEAD"],
                            capture_output=True, text=True, check=True).stdout.strip()
    live = sqlite3.connect(f"file:{HOME / 'data' / 'agent.db'}?mode=ro", uri=True)
    span = (taken.strftime("%Y-%m-%d %H:%M:%S"), at)
    gap = {t: live.execute(f"SELECT count(*) FROM {t} WHERE created_at > ? AND created_at <= ?", span).fetchone()[0]
           for t in ("item_log", "messages", "docket")}
    live.close()
    path = CASES / f"{name}.yaml"
    path.write_text(yaml.safe_dump({"name": name, "why": "", "snapshot": str(snap.relative_to(CASES)), "memory": commit,
                                    "at": at, "run": run, "k": 3, "expect": []}, allow_unicode=True, sort_keys=False))
    print(f"{path}\nsnapshot {backup.name} (taken {span[0]} UTC), memory {commit[:7]}; written between it and the run: {gap}")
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
    r = sub.add_parser("run")
    r.add_argument("name")
    r.add_argument("--k", type=int)
    r.add_argument("--code", type=Path, default=ENGINE, help="the engine to run the role on (default: this one)")
    a = p.parse_args()
    capture(a.name, a.at, a.run) if a.cmd == "capture" else run(a.name, a.k, a.code.resolve())


if __name__ == "__main__":
    main()
