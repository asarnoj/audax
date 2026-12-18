"""Director's and Manager's texts are views of the records (omgång 19, stage 2; instance/granskning/2026-12-17-omgang-19-ombyggnad.md).

Director used to write three texts of its own beside the records: the story of the owner (direction/person.md), the
situation (direction/now.md) and its working memory (arbetsminne/director.md). Three quarters of what they said
already stood in a record, and the rest drifted from the records it restated; a sweep a week went to keeping them in
step. Now they are written from the records, never by hand, and kept as files only so whoever read them reads on:

- now.md and the working memory are computed: Director's focus (from its latest run), its interpretations (the
  patterns and hypotheses), the dates ahead and what it waits for. Nothing in them can drift, being made each time.
- person.md is the one view a model writes, because drawing the threads together is the point of it. It is written
  from the beliefs and the aims only, every claim with the ids it rests on, and rewritten when a belief changed: the
  log says when (agent/events.py).

Manager's policy.md and working memory are computed the same way: the owner's own wishes about contact, the office's
conclusions about it (beliefs in the contact areas, and Manager's own), its experiments and its focus.

What a role concludes is a belief; what it is doing now is the `focus` of its run.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from pathlib import Path

from agent.beliefs import current, weight
from agent.db import Database
from agent.due import dates_text
from agent.items import Items, ref

log = logging.getLogger(__name__)

PERSON = "direction/person.md"
NOW = "direction/now.md"
WORKING = "arbetsminne/director.md"
POLICY = "policy.md"
MANAGER_WORKING = "arbetsminne/manager.md"
VIEWS = {"director": (PERSON, NOW, WORKING), "manager": (POLICY, MANAGER_WORKING)}   # a role's texts that are views now
CONTACT = ("communication", "interrupt")   # the areas of the beliefs about how the owner wants contact
HEADER = "<!-- Vy: skrivs av koden ur posterna och ändras inte här. Det som ska ändras ändras i posten. -->"
INTERPRETS = ("pattern", "hypothesis")   # Director's interpretations; preferences, facts and values are in profile.md
PERSON_KEY = "view.person"   # kv: the log position the narrative was written at
REF = re.compile(r"#U(\d+)\b")


def is_view(name: str) -> bool:
    return any(name in names for names in VIEWS.values())


async def focus(db: Database, role: str = "director") -> str:
    """What the role is doing now: the focus of its latest run that gave one. Runs from before the focus was its own
    field kept it as a section of the working memory."""
    from agent.vocab import kinds_of

    kinds = kinds_of(role)
    rows = await db.fetchall(
        f"SELECT output, finished_at FROM claude_runs WHERE kind IN ({','.join('?' * len(kinds))}) AND is_error = 0 "
        "AND output IS NOT NULL ORDER BY id DESC LIMIT 20", tuple(kinds))
    for r in rows:
        try:
            out = json.loads(r["output"])
        except ValueError:
            continue
        if not isinstance(out, dict):
            continue
        text = out.get("focus") or next((s.get("text") for s in out.get("working_memory") or []
                                         if isinstance(s, dict) and (s.get("section") or "").casefold() == "fokus"), None)
        if text and text.strip():
            return f"{text.strip()} (satt {r['finished_at'][:10]})"
    return "Inget fokus satt än."


async def interpretations(db: Database, today) -> list[str]:
    rows = await current(db, today=today, kinds=INTERPRETS)
    return [f"- {ref(b)} {b['title']} ({b['kind']}, {b.get('confidence') or 'medium'}; {weight(b)})" for b in rows]


async def waiting(db: Database, role: str = "director") -> list[str]:
    """The role's questions, experiments and steps not yet over, by date."""
    rows = await Items(db).find(("question", "experiment", "step"), open_only=True, owner=role,
                                where="review_at IS NOT NULL", order="review_at")
    return [f"- {r['review_at'][:10]} {ref(r)} ({r['owner']}): {' '.join(r['title'].split())[:120]}" for r in rows]


async def write_now(db: Database, memory: Path, now: datetime) -> None:
    """now.md and the working memory: computed, so they are as current as the records each time they are written."""
    hyp = [x for x in await interpretations(db, now.date()) if "(hypothesis," in x]
    wait = await waiting(db)
    fokus = await focus(db)
    _write(memory / NOW, "\n\n".join([
        f"# Nu\n{HEADER}",
        "## Fokus (Directors senaste körning)\n" + fokus,
        "## Tolkningar (mönster och hypoteser)\n" + ("\n".join(await interpretations(db, now.date())) or "- Inga."),
        await dates_text(db, now),
        "## Väntar på\n" + ("\n".join(wait) or "- Inget."),
    ]))
    _write(memory / WORKING, "\n\n".join([
        f"# Director\n{HEADER}",
        "## Fokus\n" + fokus,
        "## Öppna hypoteser\n" + ("\n".join(hyp) or "- Inga."),
        "## Väntar på\n" + ("\n".join(wait) or "- Inget."),
    ]))


async def write_policy(db: Database, memory: Path, now: datetime) -> None:
    """policy.md and Manager's working memory: how the owner wants contact in their own words, what the office has
    concluded about it, the experiments that test it, and Manager's focus. Read by the chat, the desk and triage."""
    rows = await current(db, today=now.date())
    own = [b for b in rows if b.get("area") in CONTACT and (b.get("source") or {}).get("type") == "owner"]
    ours = [b for b in rows if b not in own and (b.get("area") in CONTACT or b["owner"] == "manager")]
    experiments = await Items(db).find("experiment", open_only=True, owner="manager", order="review_at")
    fokus = await focus(db, "manager")
    hyp = [f"- {ref(b)} {b['title']} ({weight(b)})" for b in ours if b["kind"] == "hypothesis"]
    _write(memory / POLICY, "\n\n".join([
        f"# Policy\n{HEADER}",
        "## Läget (Managers senaste körning)\n" + fokus,
        "## Hens egna önskemål om kontakt och stil\n" + ("\n".join(f"- {ref(b)} {b['title']}" for b in own) or "- Inga än."),
        "## Kontorets slutsatser om kontakten\n" + ("\n".join(f"- {ref(b)} {b['title']} ({b['kind']}; {weight(b)})" for b in ours) or "- Inga än."),
        "## Experiment som pågår\n" + ("\n".join(f"- {ref(e)} {e['title']} ({e['status']}, avstämning {(e.get('review_at') or '-')[:10]})"
                                               for e in experiments) or "- Inga."),
    ]))
    _write(memory / MANAGER_WORKING, "\n\n".join([
        f"# Manager\n{HEADER}",
        "## Fokus\n" + fokus,
        "## Öppna hypoteser\n" + ("\n".join(hyp) or "- Inga."),
        "## Väntar på\n" + ("\n".join(await waiting(db, "manager")) or "- Inget."),
    ]))


async def write(db: Database, memory: Path, now: datetime, role: str | None = None) -> None:
    """The computed views of one role, or of every role."""
    if role in (None, "director"):
        await write_now(db, memory, now)
    if role in (None, "manager"):
        await write_policy(db, memory, now)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.rstrip() + "\n")


PERSON_PROMPT = """Write the narrative view of {owner} for an office of AI roles that works for them: the file person.md.
It is a view written from the records below, and from nothing else; it is never edited by hand, and is rewritten when
the records change. Swedish, {owner} is "hen". Sections, in this order: Vad hen vill · Vad som driver hen · Vad som
skaver · Hur hen tar sig an saker · Gränser · Det hen säger och det hen gör · Dolda tillgångar.

Rules: every claim names the ids it rests on (#U12, #S5); no dates of things to come and no statuses (they are other
views); no claim that isn't in the records; a hypothesis stays a hypothesis ("kanske", "verkar"); where records pull
against each other, say so. Draw the threads together: what the separate records have in common is the value of this
view. About 4500 characters.

The beliefs about {owner} (current):
{beliefs}

What {owner} goes for (the aims):
{aims}

Answer with the file only, starting with '# Personen'."""


async def mark(db: Database) -> int:
    """The latest change to a belief, as a position in the log."""
    r = await db.fetchone("SELECT max(e.id) AS m FROM item_events e JOIN items i ON i.id = e.item_id WHERE i.form = 'belief'")
    return (r["m"] if r else None) or 0


async def write_person(db: Database, gate, settings, memory: Path, force: bool = False) -> str:
    """Rewrites person.md when a belief changed since it was written. Returns what was done."""
    from agent.claude_gate import ClaudeTask, Priority
    from agent.pursuits import Pursuits

    at = await mark(db)
    if not force and str(at) == (await db.kv_get(PERSON_KEY) or "") and (memory / PERSON).exists():
        return "oförändrad"
    rows = await current(db, kinds=("preference", "fact", "value", *INTERPRETS))
    if not rows:
        return "inga uppfattningar än"
    beliefs = "\n".join(
        f"#U{b['id']} [{b['kind']}{', ' + b['bubble'] if b.get('bubble') else ''}; {weight(b)}] {b['title']}"
        + (f"\n    {' '.join((b.get('observations') or '').split())[:400]}" if b.get("observations") else "") for b in rows)
    result = await gate.run(ClaudeTask(
        kind="person_view", priority=Priority.MANAGER, model=settings.models.director, effort="low", allowed_tools=[], max_turns=2,
        prompt=PERSON_PROMPT.format(owner=settings.owner or "ägaren", beliefs=beliefs,
                                    aims=await Pursuits(db, settings.timezone).overview(notes=False, ideas=False))))
    text = (result.text or "").strip()
    if result.is_error or not text.startswith("# Personen"):
        log.warning("person view not written: %s", result.error or text[:80])
        return "kunde inte skrivas"
    held = {b["id"] for b in rows}
    unknown = sorted({int(n) for n in REF.findall(text)} - held)
    if unknown:   # a claim resting on a belief that doesn't hold isn't the records' view: shown, not kept silently
        log.warning("person view cites beliefs that don't hold: %s", unknown)
    head, _, body = text.partition("\n")
    _write(memory / PERSON, f"{head}\n{HEADER}\n{body}")
    await db.kv_set(PERSON_KEY, str(at))
    return "omskriven" + (f" (hänvisar till #U{', #U'.join(map(str, unknown))} som inte gäller)" if unknown else "")


def main() -> None:
    """python -m agent.views [--person]: writes the views now (after the migration, or to look at them)."""
    import argparse
    import asyncio

    from agent.claude_gate import ClaudeGate
    from agent.config import load_settings

    p = argparse.ArgumentParser()
    p.add_argument("--person", action="store_true", help="also rewrite person.md with a model run")
    args = p.parse_args()

    async def run() -> None:
        from zoneinfo import ZoneInfo

        s = load_settings()
        db = Database(s.database)
        await db.open()
        try:
            memory = s.workspace / "memory"
            await write(db, memory, datetime.now(ZoneInfo(s.timezone)))
            print("now.md, policy.md och arbetsminnena skrivna")
            if args.person:
                print("person.md:", await write_person(db, ClaudeGate(db, s.workspace), s, memory, force=True))
        finally:
            await db.close()

    asyncio.run(run())


if __name__ == "__main__":
    main()
