"""The read-through (instance/granskning/2026-12-03-omgang-17-tre-problem.md, B): once a week one run reads what the
roles read, whole, and names what contradicts itself or has passed.

The office writes the same facts in free text in many places (a goal's notes, now.md, person.md, a working memory,
a mission's goal), at different times, and when the situation changes only some of them are rewritten. 1 Dec, one
prompt of Director's said the owner had not chosen a track while the profile in the same prompt said they had, and
planned a hackathon demo the owner had struck a week before. The code catches a next step that names a passed day or
a closed item (agent/points.py, stale), but not two texts that disagree: that takes judgement, and a long context is
what a model reads well. So the read-through reads the latest night prompt of each role, with the engine's own
instructions taken out and repeated lines shown once, and each thing it finds becomes a numbered line in a point for
the role that owns the text, who corrects it or says why it holds.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta

from agent import docket
from agent.claude_gate import ClaudeTask, Priority, QuotaPaused
from agent.db import Database
from agent.forms import LETTERS
from agent.items import Items, parse_ref
from agent.points import REVIEWED, owner_of
from agent.prompts import DIR as PROMPTS, personalize

log = logging.getLogger(__name__)

KEY = "audit.last"
EVERY = timedelta(days=7)
READS = ("director_understand", "manager", "researcher_plan", "assistant_night")   # what the roles read at night
MAX_EACH = 130_000      # characters of one role's prompt
LONG_LINE = 40          # a line this long repeated in another prompt is shown once
MAX_FOUND = 40

SCHEMA = {
    "type": "object",
    "properties": {
        "found": {"type": "array", "description": "Each thing that contradicts something else or has passed; [] if none",
                  "items": {"type": "object", "properties": {
                      "where": {"type": "string", "description": "the text to correct: an id (#S7, #U38, #T279), or a file "
                                "(policy.md, arbetsminne/<role>.md), or 'mission <id>'. Director's texts (direction/*, "
                                "arbetsminne/director.md) are written from the records: name the record they come from"},
                      "role": {"type": "string", "enum": list(REVIEWED),
                               "description": "who owns that text, if it is not an id (policy.md manager, "
                                              "missions researcher, profile assistant, a working memory its role)"},
                      "says": {"type": "string", "description": "Swedish: what it says, quoted short"},
                      "but": {"type": "string", "description": "Swedish: what shows it doesn't hold: the other text with its id or "
                                                               "place, or the day that has passed"},
                      "fix": {"type": "string", "description": "Swedish: what it should say now, or 'stryk'"},
                  }, "required": ["where", "role", "says", "but"]}},
        "summary": {"type": "string", "description": "Swedish, one or two sentences: how true the material is as a whole"},
    },
    "required": ["found", "summary"],
}

PROMPT = """You read what the roles of Audax, a personal agent for {owner}, read at night: below are their latest night
prompts, with the engine's own instructions taken out and lines repeated across them shown once. The roles write
these texts themselves, at different times, and the same fact often stands in several places.

Your one task: find what is no longer true in this material, so the role that wrote it can correct it.
- **Contradictions:** two places that say different things about the same matter (a goal says something is undecided
  that a belief says was decided; a plan builds on something the owner struck; a text says a project is untouched
  while the activity shown says otherwise). Name both places.
- **Passed:** something that speaks of a day, an event or a state as coming or open when it has passed or closed
  (today is {today}), and still steers: a window, a next step, a "follow X", a line in a profile.
Not: style, length, duplicates that agree, history told as history, what you merely think could be better, and
nothing about the engine's instructions. When the conversation or the owner's own words settle it, they win over the
office's notes. Be specific: quote short, give ids. If everything holds, say so with an empty list.

{material}
"""


def _static_lines() -> set[str]:
    """Every line of the engine's prompt files: instructions, not what the roles wrote."""
    lines = set()
    for f in PROMPTS.glob("*.md"):
        lines.update(x.strip() for x in personalize(f.read_text()).splitlines() if x.strip())
    return lines


def material(prompts: dict[str, str]) -> str:
    """The prompts with instructions taken out and long lines that already appeared shown once."""
    static, seen, out = _static_lines(), set(), []
    for kind, text in prompts.items():
        kept = []
        for line in text[:MAX_EACH].splitlines():
            s = line.strip()
            if s in static:
                continue
            if len(s) >= LONG_LINE:
                if s in seen:
                    continue
                seen.add(s)
            kept.append(line)
        body = re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()
        out.append(f"===== What {kind} read =====\n{body}")
    return "\n\n".join(out)


async def latest_prompts(db: Database, days: int = 8) -> dict[str, str]:
    out = {}
    for kind in READS:
        row = await db.fetchone("SELECT prompt FROM claude_runs WHERE kind = ? AND prompt IS NOT NULL AND created_at >= datetime('now', ?) "
                                "ORDER BY id DESC LIMIT 1", (kind, f"-{days} days"))
        if row and row["prompt"]:
            out[kind] = row["prompt"]
    return out


async def role_for(db: Database, found: dict) -> str:
    """An id goes to the role that owns the item; anything else to the role the reader named."""
    m = re.match(r"\s*#?([A-Z])(\d+)\b", found.get("where") or "")
    if m and m.group(1) in LETTERS:
        item = await Items(db).get(parse_ref(m.group(0)) or 0)
        if item and item["form"] == LETTERS[m.group(1)]:
            return owner_of(item)
    return found.get("role") if found.get("role") in REVIEWED else "director"


def _line(f: dict) -> str:
    text = f"{f['where']}: \"{f['says']}\" · men: {f['but']}"
    return text + (f" · nu: {f['fix']}" if f.get("fix") else "")


async def raise_points(db: Database, found: list[dict]) -> dict[str, int]:
    by_role: dict[str, list[str]] = {}
    for f in found[:MAX_FOUND]:
        if f.get("where") and f.get("says") and f.get("but"):
            by_role.setdefault(await role_for(db, f), []).append(_line(f))
    for role, lines in by_role.items():
        await docket.raise_point(
            db, role, f"audit:{role}", "audit",
            f"Genomläsningen: {len(lines)} sak(er) i det du skrivit som säger emot annat eller har passerat",
            "\n".join(docket.numbered(lines)) + "\nCorrect each text where it stands (update, with a note), or say why it holds. The owner's own words you don't "
            "rewrite: ask them, or say until when they held.",
            cap=6000)
    return {r: len(x) for r, x in by_role.items()}


async def due(db: Database, now: datetime) -> bool:
    last = await db.kv_get(KEY)
    return not last or now - datetime.fromisoformat(last) >= EVERY


async def run(db: Database, gate, settings, owner: str, now: datetime, forced: bool = False) -> bool:
    """The weekly read-through. True when done or not due; False to try again (the quota)."""
    if not forced and not await due(db, now):
        return True
    prompts = await latest_prompts(db)
    if not prompts:
        return True
    task = ClaudeTask(kind="audit", prompt=PROMPT.format(owner=owner, today=f"{now:%Y-%m-%d}", material=material(prompts)),
                      priority=Priority.MANAGER, model=settings.models.reflect, effort="medium", output_schema=SCHEMA, max_turns=3)
    try:
        result = await gate.run(task)
    except QuotaPaused:
        return False
    out = result.structured
    if result.is_error or not isinstance(out, dict):
        log.warning("read-through failed: %s", result.error or "no structured answer")
        return False
    counts = await raise_points(db, out.get("found") or [])
    await db.kv_set(KEY, now.isoformat())
    log.info("read-through: %s (%s)", counts or "nothing found", out.get("summary", ""))
    return True
