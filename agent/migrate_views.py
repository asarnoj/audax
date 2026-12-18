"""A role's texts become records, once per instance (omgång 19, steg 2).

The texts a role writes (Director: person.md, now.md and its working memory) mostly restate records that exist; the
rest is interpretation the office keeps nowhere else. `propose` has a model split each text into its claims and say,
for each, where it lives: in records that exist (`restates`), in what the code can compute (`computed`: dates, what
waits, a timeline), in a new record (`new`: a belief with its kind, confidence and what it rests on), as support for an
existing belief (`supports`), in the role's focus (`focus`), or nowhere any more (`stale`). The proposal is written as
JSON and as a Swedish review. `apply` writes the new records and observations, and nothing else: the texts stay until
the views replace them.

    python -m agent.migrate_views propose director        # writes data/migration/director-<date>.{json,md}
    python -m agent.migrate_views apply data/migration/director-<date>.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

from agent.claude_gate import ClaudeGate, ClaudeTask, Priority
from agent.config import load_settings
from agent.db import Database
from agent.items import Items

TEXTS = {
    "director": ("direction/person.md", "direction/now.md", "arbetsminne/director.md"),
    "manager": ("policy.md", "arbetsminne/manager.md"),
    "assistant": ("arbetsminne/assistant.md",),
    "researcher": ("arbetsminne/researcher.md", "research/maps/*.md"),
}
# What a new record usually is in each role's texts.
ABOUT = {
    "director": "These are Director's texts: the story of the owner, the situation and its working memory. Most new "
                "claims are interpretations of the owner (hypothesis, pattern, value).",
    "manager": "These are Manager's texts: the policy for the owner's attention, the rhythm and the tone, and its working "
               "memory. A rule for how the office reaches the owner is a `practice` resting on what was seen (the "
               "experiments, #E, and how contacts landed); the owner's own wishes about style are a `preference` with "
               "their words verbatim in the observations. A rule that only restates an experiment's result restates it.",
    "assistant": "This is the Assistant's working memory: the threads of the conversation, what the owner cares about "
                 "now, promises and what it learned about how the owner wants things. Ongoing threads, promises and "
                 "what waits for an answer are usually computed (open items, bookings, unanswered contacts); what the "
                 "owner said is a belief with source owner and is restated if it exists; a lesson about how to talk with "
                 "them is a `practice`.",
    "researcher": "These are Researcher's working memory and its search maps (one per mission: the segments of the "
                  "space, where they publish, methods, gaps). A fact about a source or a segment (where something is "
                  "published, that a site needs a login, that a career page fails) is a `fact`; a way to search is a "
                  "`practice`; a guess about where something can be found is a `hypothesis`. For a claim from a map, "
                  "the belief's subject is the map's name (the file name without .md), so the map can be written "
                  "from its beliefs. Watched sources, missions, leads and steps are records: restated or computed.",
}
KINDS = ("preference", "fact", "pattern", "value", "hypothesis", "practice")
WHERE = ("restates", "computed", "new", "supports", "focus", "stale")

SCHEMA = {
    "type": "object",
    "properties": {
        "claims": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "file": {"type": "string"},
                    "section": {"type": "string"},
                    "claim": {"type": "string", "description": "Swedish: the claim, as short as it can be said"},
                    "where": {"type": "string", "enum": list(WHERE)},
                    "ids": {"type": "array", "items": {"type": "string"},
                            "description": "restates/supports/stale: the records (#U12, #S5) it lives in, supports or is contradicted by"},
                    "why": {"type": "string", "description": "Swedish, short: why it goes where it goes"},
                    "belief": {
                        "type": ["object", "null"],
                        "description": "new: the belief to create; supports: the observation line to add",
                        "properties": {
                            "kind": {"type": "string", "enum": list(KINDS)},
                            "title": {"type": "string", "description": "Swedish: the belief in one sentence"},
                            "subject": {"type": "string"},
                            "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
                            "observations": {"type": "string",
                                             "description": "one per line: 'YYYY-MM-DD: what was seen (ref)'; only what the texts or records show"},
                        },
                    },
                },
                "required": ["file", "claim", "where", "ids", "why"],
            },
        },
        "focus": {"type": "string", "description": "Swedish: the role's focus now, in two or three sentences with ids"},
    },
    "required": ["claims", "focus"],
}

PROMPT = """You split an office role's texts into the claims they make, and say where each claim lives, so the texts
can be replaced by records and by views computed from them. Nothing is lost that the office does not keep elsewhere;
nothing is invented.

For each claim (a line, or a sentence of a paragraph):
- restates: everything it says is in the records listed below (give their ids). A claim that cites ids and only
  summarises them restates them.
- computed: dates, what waits, a timeline of how the picture changed, the next step of an aim: the code can compute it
  from the records (give the ids it would come from).
- new: an interpretation, pattern or fact that no record holds. Propose one belief: its kind (hypothesis when it is
  the office's guess; pattern, value, preference or fact only when the owner's own words or deeds show it), a one-sentence
  Swedish title, a subject, a confidence, and its observations from what the texts and records show, with refs. Quotes of
  the owner's words stay verbatim.
- supports: a record holds it, but the text adds evidence: the id, and the observation line to add.
- focus: what the role is working on now. It becomes the role's focus, not a record: also write the focus as a whole.
- stale: no longer true, or contradicted by a record (give the id, and why).

Be strict: a claim that a record already says is `restates`, even if the text says it better. Split a sentence that
does two things. Write in Swedish. The run is at {now} UTC.
"""


def _records(rows: list) -> str:
    return "\n".join(f"#{r['letter']}{r['id']} {r['form']}/{r['kind'] or '-'} {r['status']}: {r['title'][:160]}"
                     + (f" [{r['confidence']}]" if r["confidence"] else "") for r in rows)


async def propose(role: str, out_dir: Path) -> Path:
    from agent.forms import FORMS

    settings = load_settings()
    db = Database(settings.database)
    await db.open()
    try:
        memory = settings.workspace / "memory"
        names = [str(p.relative_to(memory)) for pattern in TEXTS[role] for p in sorted(memory.glob(pattern))]
        texts = {name: (memory / name).read_text() for name in names}
        rows = await db.fetchall(
            "SELECT id, form, kind, status, title, json_extract(data, '$.confidence') AS confidence FROM items "
            "WHERE status NOT IN ('superseded', 'retracted', 'dismissed', 'done', 'cancelled') ORDER BY id")
        rows = [{**dict(r), "letter": FORMS[r["form"]].letter} for r in rows if r["form"] in FORMS]
        now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M")
        prompt = (PROMPT.format(now=now) + "\n" + ABOUT[role] + "\n\n# The records\n" + _records(rows)
                  + "".join(f"\n\n# {name}\n{text}" for name, text in texts.items()))
        gate = ClaudeGate(db, settings.workspace)
        result = await gate.run(ClaudeTask(kind="migrate_views", prompt=prompt, priority=Priority.BACKGROUND, model="opus",
                                           output_schema=SCHEMA, max_turns=3))
        if result.is_error or not isinstance(result.structured, dict):
            raise RuntimeError(result.error or "no proposal")
        proposal = {"role": role, "at": now, "texts": {n: len(t) for n, t in texts.items()}, **result.structured}
    finally:
        await db.close()
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{role}-{now[:10]}.json"
    path.write_text(json.dumps(proposal, ensure_ascii=False, indent=1))
    path.with_suffix(".md").write_text(review(proposal))
    return path


def review(p: dict) -> str:
    """The proposal in Swedish, for the owner to read before anything is applied."""
    claims = p["claims"]
    count = {w: sum(1 for c in claims if c["where"] == w) for w in WHERE}
    label = {"restates": "finns redan som post", "computed": "räknas fram av koden", "new": "blir en ny uppfattning",
             "supports": "stöder en befintlig uppfattning", "focus": "blir fokus", "stale": "gäller inte längre"}
    lines = [f"# Flytten av {p['role']}s texter ({p['at']} UTC)", "",
             "Texterna: " + ", ".join(f"`{n}` {c} tecken" for n, c in p["texts"].items()) + ".", "",
             "| Var påståendet hamnar | Antal |", "|---|---|"]
    lines += [f"| {label[w]} | {count[w]} |" for w in WHERE] + [f"| **totalt** | **{len(claims)}** |", ""]
    for w, head in (("new", "Nya uppfattningar (granska dessa)"), ("supports", "Stöd till befintliga uppfattningar"),
                    ("stale", "Gäller inte längre"), ("focus", "Fokus")):
        part = [c for c in claims if c["where"] == w]
        if not part:
            continue
        lines += [f"## {head}", ""]
        for i, c in enumerate(part, 1):
            b = c.get("belief") or {}
            lines.append(f"{i}. **{b.get('title') or c['claim']}**" + (f" ({b.get('kind')}, {b.get('confidence')})" if w == "new" else "")
                         + (f" → {', '.join(c['ids'])}" if c["ids"] else ""))
            lines.append(f"   - ur `{c['file']}`{' / ' + c['section'] if c.get('section') else ''}: {c['claim']}")
            if b.get("observations"):
                lines += [f"   - {o}" for o in b["observations"].splitlines() if o.strip()]
            lines.append(f"   - varför: {c['why']}")
        lines.append("")
    lines += ["## Fokus som helhet", "", p["focus"], "", "## Det som redan finns eller räknas fram", ""]
    for c in claims:
        if c["where"] in ("restates", "computed"):
            lines.append(f"- {c['claim']} → {', '.join(c['ids']) or '-'} ({label[c['where']]})")
    return "\n".join(lines) + "\n"


async def apply(path: Path, skip: set[int] | None = None) -> dict:
    """Writes the new beliefs and the observations the owner approved (`skip`: numbers in the review's list of new
    beliefs to leave out). The texts are left as they are."""
    p = json.loads(path.read_text())
    settings = load_settings()
    db = Database(settings.database)
    await db.open()
    made, supported = [], []
    try:
        items = Items(db)
        new = [c for c in p["claims"] if c["where"] == "new" and c.get("belief")]
        for n, c in enumerate(new, 1):
            if skip and n in skip:
                continue
            b = c["belief"]
            made.append(await items.create(
                "belief", b["title"], p["role"], kind=b["kind"], owner=p["role"], status="current",
                data={"subject": b.get("subject"), "confidence": b.get("confidence"), "observations": b.get("observations")},
                source={"type": "inferred", "by": p["role"], "from": f"{c['file']} (flytten {p['at'][:10]})"},
                note=f"flyttad ur {c['file']}", cause=f"migration:{path.name}"))
        for c in p["claims"]:
            if c["where"] != "supports" or not c.get("belief") or not c["ids"]:
                continue
            ref = c["ids"][0]
            if not ref.startswith("#U") or not ref[2:].isdigit():
                continue
            item = await items.get(int(ref[2:]))
            line = (c["belief"].get("observations") or "").strip()
            if item and line and line not in (item.get("observations") or ""):
                await items.update(item["id"], p["role"], data={"observations": ((item.get("observations") or "") + "\n" + line).strip()},
                                   note=f"stöd ur {c['file']} (flytten)", cause=f"migration:{path.name}")
                supported.append(item["id"])
    finally:
        await db.close()
    return {"created": made, "supported": supported}


def main() -> None:
    a = argparse.ArgumentParser(prog="python -m agent.migrate_views")
    sub = a.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("propose")
    p.add_argument("role", choices=sorted(TEXTS))
    q = sub.add_parser("apply")
    q.add_argument("path", type=Path)
    q.add_argument("--skip", default="", help="numbers of new beliefs to leave out, e.g. 3,7")
    args = a.parse_args()
    if args.cmd == "propose":
        print(asyncio.run(propose(args.role, load_settings().database.parent / "migration")))
    else:
        print(asyncio.run(apply(args.path, {int(x) for x in args.skip.split(",") if x.strip()})))


if __name__ == "__main__":
    main()
