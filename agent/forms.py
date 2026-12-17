"""The forms (layer 1 of the office, instance/granskning/2026-10-20-omgang-1-grunden.md): what kinds of things the roles
can create, what each must contain, and who may write what.

Everything worth following over time is an item in one table (agent/items.py) with the same core: an id, a form, an
owner, a status, what it serves (parent), where it came from (source), when it should be looked at again and how
long it holds. Each form adds its own fields, checked here, so a plan can't become an idea by mistake and an
experiment can't run without a date to judge it. What the roles put *in* the forms is theirs (layer 2); a new form
is a new entry here, not a new table.

The ids carry the form's letter (#S5, #U31), so they read as what they are. They are the office's tools, never
shown to the owner.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import date, datetime

ROLES = ("assistant", "director", "researcher", "manager")
# The profile's sections, in order (agent/beliefs.py renders the profile from the current beliefs).
AREAS = ("who", "compensate", "social", "limits", "school", "interests", "opportunities", "not_interested", "interrupt",
         "schedule", "communication", "name", "other")
# The experience settings the engine follows (agent/assumptions.py has what each means).
SETTINGS = ("quiet_hours", "daily_contacts", "bundle_times", "message_length")
SOURCE_TYPES = ("owner", "observed", "inferred", "external", "assumed")   # assumed: a starting assumption of the system, never confirmed   # the owner said it · seen in what happened · a role's conclusion · a source outside


class FormError(ValueError):
    """What is wrong with an item, in words the role can act on."""


@dataclass(frozen=True)
class Field:
    name: str
    type: str = "text"   # text | date | datetime | int | url | bool | enum | takes
    required: bool = False
    choices: tuple[str, ...] = ()
    help: str = ""
    max: int = 0         # a text field's size: it holds where things stand, the history goes to the item's log (omgång 16)


@dataclass(frozen=True)
class Form:
    name: str
    letter: str
    label: str           # Swedish, for the pages
    help: str
    statuses: dict[str, tuple[str, ...]]   # kind -> statuses, first is the default; "" is the only kind of a form without kinds
    closed: tuple[str, ...]                # statuses that mean it is over
    fields: tuple[Field, ...] = ()
    needs_review: bool = False             # must have a date to be looked at again (nothing runs forever)
    needs_source: bool = False             # must say where it came from

    @property
    def kinds(self) -> tuple[str, ...]:
        return tuple(k for k in self.statuses if k)

    def statuses_of(self, kind: str | None) -> tuple[str, ...]:
        return self.statuses.get(kind or "", ())

    def field(self, name: str) -> Field | None:
        return next((f for f in self.fields if f.name == name), None)


AIM_OPEN = ("active", "paused", "interested", "preparing", "applied", "interviewing", "offer", "exploring", "shared")

FORMS: dict[str, Form] = {f.name: f for f in (
    Form(
        "aim", "S", "Spår",
        "What the owner goes for: a goal (what they want and why, what helps, what is noise, and its plan in steps), a "
        "project, an opportunity they showed interest in, applied to or turned down, or an idea Director is thinking through.",
        {
            "goal": ("active", "paused", "done", "dropped"),
            "project": ("active", "paused", "done", "dropped"),
            "pursuit": ("interested", "preparing", "applied", "interviewing", "offer", "accepted", "rejected", "declined", "missed"),
            "idea": ("exploring", "shared", "dismissed"),
        },
        closed=("done", "dropped", "accepted", "rejected", "declined", "missed", "dismissed"),
        fields=(
            Field("why", help="Swedish: why it matters to the owner", max=400),
            Field("about", help="Swedish notes: a goal's what helps, what is noise and where it stands; an idea's content", max=900),
            Field("next_step", help="Swedish, short", max=250),
            Field("takes", "takes", help="a goal's or project's prerequisites: one line per thing that has to be made, gathered "
                  "or learned before it can be reached, as 'what · how long it takes to prepare · har: ja|nej|delvis|okänt · "
                  "före: a date, an #id or -', e.g. 'Portfolio med 10 mönster · 4 veckor · har: okänt · före: #S12'. "
                  "An #id is a date with a source and moves only with it; your own date may move later only as a slip, "
                  "with the reason in the note, and the line keeps the first date", max=700),
            Field("deadline", "date"),
            Field("remind_at", "date", help="an opportunity not yet applied to: when a nudge would help most"),
            Field("organization"),
            Field("url", "url"),
            Field("candidate_id", "int"),
            Field("nudged_at", "datetime"),
            Field("nudge_candidate_id", "int"),
            Field("opportunity", "int", help="the #O it is about (an opportunity): its link and dates come from there"),
        ),
    ),
    Form(
        "step", "T", "Steg",
        "One step of a plan: the plan of a goal, a project or an experiment is its steps. Each has an owner (the role "
        "that does it), when (a date, or after something), and what counts as done.",
        {"": ("planned", "doing", "waiting", "done", "dropped")},
        closed=("done", "dropped"),
        fields=(
            Field("action", "enum", True, ("ask_owner", "tell_owner", "research", "decide", "check", "other"),
                  "what kind of work: ask the owner, tell the owner, research, decide, check, other"),
            Field("done_when", required=True, help="Swedish: what counts as done", max=300),
            Field("after", help="Swedish: a condition instead of (or as well as) a date"),
            Field("result", help="Swedish: what came of it", max=700),
        ),
        needs_review=True,
    ),
    Form(
        "experiment", "E", "Experiment",
        "Something a role tries, to improve (make what is there better) or to explore (try something outside the current "
        "goals, to see if it opens something). It must end in a decision.",
        {"improve": ("planned", "running", "evaluating", "kept", "adjusted", "dropped"),
         "explore": ("planned", "running", "evaluating", "kept", "adjusted", "dropped")},
        closed=("kept", "adjusted", "dropped"),
        fields=(
            Field("area", help="what it is about: content, initiative, timing, amount, tone, format …"),
            Field("hypothesis", required=True, help="Swedish: what we expect"),
            Field("intervention", required=True, help="Swedish: what is done"),
            Field("measure", required=True, help="Swedish: what will show whether it worked"),
            Field("outcome", help="Swedish: what happened", max=900),
            Field("decision", help="Swedish: keep, adjust or drop, and why", max=500),
            Field("setting", "enum", False, SETTINGS, "set by the engine: the experience setting this tries (agent/assumptions.py)"),
            Field("test_value", help="set by the engine: the value tried"),
            Field("starts", help="set by the engine: when the trial began, YYYY-MM-DD HH:MM"),
        ),
        needs_review=True,
    ),
    Form(
        "belief", "U", "Uppfattning",
        "Something Audax holds about the owner: a preference, a fact, a pattern, a value or a hypothesis; or how the office "
        "acts (practice: a rule in the policy, a filter in now.md, a lesson). Each with its source, what it rests on "
        "(observations), how sure, and how long it holds. A new one can replace an older one; the old one stays in the "
        "history. Everything that steers what Audax does rests on one (omgång 13).",
        {k: ("current", "superseded", "retracted") for k in ("preference", "fact", "pattern", "value", "hypothesis", "practice")},
        closed=("superseded", "retracted"),
        fields=(
            Field("area", "enum", False, AREAS, "where it belongs in the profile: " + ", ".join(AREAS)),
            Field("subject", help="what it is about, a few words (\"bank\", \"utbyte\", \"meddelandelängd\")"),
            Field("confidence", "enum", False, ("low", "medium", "high")),
            Field("bubble", "enum", False, ("excludes", "maybe_limit", "never_considered"),
                  "excludes: the owner ruled it out · maybe_limit: may be uncertainty rather than what they want · "
                  "never_considered: nowhere in the picture of them"),
            Field("scope", help="Swedish: when it holds, if not always (\"under tentaperioden\")"),
            Field("setting", "enum", False, SETTINGS,
                  "a belief the desk reads, binding only when the owner said it (agent/assumptions.py): quiet_hours (HH:MM-HH:MM), daily_contacts "
                  "(a number), bundle_times (HH:MM,HH:MM or inga), message_length (characters)"),
            Field("value", help="the setting's value, e.g. 22:00-06:30"),
            Field("observations", help="what it rests on, one per line: 'YYYY-MM-DD: what was seen (ref)'. Add a line when "
                  "something new supports or contradicts it; the code shows how much rests on it"),
        ),
        needs_source=True,
    ),
    Form(
        "question", "Q", "Fråga",
        "Something a role doesn't know and that matters: what is unclear, what hangs on it, its best guess now, what would "
        "settle it, and where the answer comes from: the owner, another role, the world (Researcher finds out) or itself "
        "(an experiment, or a signal to wait for). The answer comes back to the one who asked, who says what it meant.",
        {k: ("open", "asked", "answered", "unanswered", "settled", "dropped") for k in ("clarify", "intent", "check", "followup", "challenge")},
        closed=("answered", "unanswered", "settled", "dropped"),
        fields=(
            Field("to", "enum", True, ("owner", *ROLES, "world", "self"),
                  help="who answers: owner (the Assistant asks), a role, world (a step for Researcher), self (an experiment or a signal)"),
            Field("why", required=True, help="Swedish: what hangs on it"),
            Field("guess", help="Swedish: your best guess now, and how sure"),
            Field("settles_it", help="Swedish: what would settle it"),
            Field("context", help="Swedish: what the asker knows that helps ask it well and follow up: background, what was said before, what to leave alone", max=900),
            Field("answer", help="Swedish: the answer, in the owner's words where possible"),
            Field("conclusion", help="Swedish: what the answer meant, and what changed because of it", max=600),
            Field("asked_at", "datetime"),
            Field("reminded_at", "datetime", help="when the Assistant brought it up once more, after it was forgotten in a conversation"),
        ),
    ),
    Form(
        "opportunity", "O", "Möjlighet",
        "One real thing out there that the owner could apply to or go to: a job posting, a programme, an event, a course, "
        "a competition. One item per real thing, with its exact link, so two postings with the same title for different "
        "places stay two, and copies of one posting on other sites are the same. Every fact says where it comes from.",
        {k: ("open", "upcoming", "closed", "gone") for k in ("job", "programme", "event", "course", "competition", "other")},
        closed=("closed", "gone"),
        fields=(
            Field("url", "url", True, help="the exact page of this thing: the posting for this place, not a search or a sibling posting"),
            Field("organization", required=True),
            Field("place", help="where, as the page says it (cities one can choose, online)"),
            Field("deadline", "date", help="last day to apply"),
            Field("date", "date", help="when it happens (an event)"),
            Field("who", help="Swedish: who may apply, as the page says it"),
            Field("checked", "enum", False, ("page", "other_sites", "search_results"),
                  help="where the facts come from: the page at url itself, copies elsewhere, or only search results"),
            Field("unconfirmed", help="Swedish: what is not confirmed by the page itself"),
            Field("also_at", help="other addresses that lead to this same thing, one per line"),
            Field("differs_from", help="Swedish: similar things it is NOT, and how it differs (e.g. the London posting #O12)"),
        ),
    ),
    Form(
        "rule", "G", "Regel",
        "Something the code does without Claude, made by a role: a filter for a source, a check before something is sent.",
        {"": ("active", "paused", "retired")},
        closed=("retired",),
        fields=(
            Field("applies_to", required=True, help="a source id, a kind of finding, or all"),
            Field("condition", required=True, help="when it applies"),
            Field("action", "enum", True, ("drop", "hold", "tag", "check")),
            Field("reason", required=True, help="Swedish: why"),
            Field("hits", "int"),
        ),
    ),
    Form(
        "wanted", "J", "Efterlysning",
        "Something the owner asked Audax to look for (instance/granskning/2026-11-02-omgang-10-sokningen.md), or found "
        "themselves (a miss). It is investigated before it is watched: what it is called, who is behind it, when it "
        "happened before, whether and when it recurs, where it is announced. The code checks the chosen watches against "
        "the earlier rounds and wakes it again near its window, when its watches stay quiet, or after a miss.",
        {k: ("investigating", "waiting", "watching", "found", "ended") for k in ("request", "miss")},
        closed=("ended",),
        fields=(
            Field("asked", required=True, help="the owner's own words"),
            Field("interpretation", help="Swedish: what is looked for, as understood", max=600),
            Field("missed_url", "url", help="a miss: where the owner found it"),
            Field("names", help="JSON list: what it is called"),
            Field("organizer"),
            Field("past", help="JSON list of {date, title, url}: earlier rounds"),
            Field("cycle", help="JSON {kind, window_start MM-DD, window_end MM-DD, note}"),
            Field("channels", help="JSON list of {kind, name, url, why}: where it is announced"),
            Field("watches", help="JSON list of the watched sources' ids"),
            Field("checks", help="JSON list of {watch, result pass|fail|unverifiable, note}: the watches against the past"),
            Field("finding", help="the last one found: title (url)"),
            Field("question", help="the #Q put to the owner, while it waits"),
            Field("post_mortem", help="a miss: Swedish, why it was missed and what changed", max=900),
            Field("why_now", help="why it is investigated now"),
            Field("investigated_at", help="when it was last investigated, local time"),
            Field("tries", "int", help="investigations in a row whose watches all failed the check"),
            Field("coverage", help="JSON {covers, gaps, check_yourself}: what the watches see and don't, for the owner"),
            Field("reported", help="when the owner was told how it is watched (YYYY-MM-DD)"),
            Field("blind_since", help="since when none of its watches can be read, local time"),
            Field("blind_told", help="when the owner was told it can't be seen, local time"),
        ),
    ),
    Form(
        "routine", "N", "Rutin",
        "Work that recurs: watching a source, a search, a check-in. It serves something (its parent) or was asked for by "
        "the owner, and ends when that is done.",
        {"": ("active", "paused", "ended")},
        closed=("ended",),
        fields=(
            Field("what", required=True, help="Swedish: what is done"),
            Field("cadence", help="how often, in words or as an interval"),
            Field("ends_when", help="Swedish"),
            Field("config", help="JSON for the code that runs it"),
            Field("health", help="what the last runs gave, or failed with"),
        ),
    ),
)}

LETTERS = {f.letter: f.name for f in FORMS.values()}
CORE = ("id", "form", "kind", "title", "status", "owner", "parent_id", "source", "review_at", "valid_until",
        "by", "run_id", "created_at", "updated_at")

# Who may create which forms. Every role may update and close what it owns; the exceptions below are the owner's
# words (the Assistant records them wherever they land) and Director's oversight of goals and beliefs.
CREATE = {
    "assistant": {"aim", "belief", "question", "step", "wanted"},
    "director": {"aim", "belief", "question", "step", "experiment", "rule"},
    "researcher": {"step", "question", "rule", "routine", "opportunity", "experiment", "wanted", "belief"},
    "manager": {"belief", "question", "step", "experiment", "rule", "routine"},
}
UPDATE_ANY = {
    "assistant": {"aim", "belief", "question", "step"},
    "director": {"aim", "belief"},
}


def may(role: str, action: str, form: str, owner: str | None = None) -> bool:
    if role in ("system", "owner"):
        return True
    if action == "create":
        return form in CREATE.get(role, set())
    return owner == role or form in UPDATE_ANY.get(role, set())


def check(form_name: str, kind: str | None, status: str | None, data: dict, *, title: str | None, source: dict | None,
          review_at: str | None, creating: bool, sized: bool = False) -> tuple[str, str | None, str, dict]:
    """Checks an item against its form. Returns (form, kind, status, data) cleaned, or raises FormError with every
    problem at once. `sized`: a role's write, held to the fields' sizes."""
    form = FORMS.get(form_name)
    if form is None:
        raise FormError(f"No form called {form_name!r}. Forms: {', '.join(FORMS)}.")
    problems = []
    if form.kinds:
        if kind not in form.kinds:
            problems.append(f"kind must be one of {', '.join(form.kinds)}")
    else:
        kind = None
    allowed = form.statuses_of(kind)
    if status is None and creating:
        status = allowed[0] if allowed else None
    if status is not None and allowed and status not in allowed:
        problems.append(f"status must be one of {', '.join(allowed)}")
    if creating and not (title or "").strip():
        problems.append("a title is needed")
    clean = {}
    for name, value in data.items():
        f = form.field(name)
        if f is None:
            problems.append(f"{form.name} has no field {name!r} (fields: {', '.join(x.name for x in form.fields)})")
            continue
        if value in (None, ""):
            clean[name] = None
            continue
        try:
            clean[name] = _value(f, value)
        except ValueError as e:
            problems.append(f"{name}: {e}")
            continue
        if sized and f.max and len(clean[name]) > f.max:
            problems.append(f"{name} is {len(clean[name])} characters, the limit is {f.max}: write where it stands now; "
                            "what happened on the way goes in the note, which is kept in the item's history")
    if creating:
        for f in form.fields:
            if f.required and clean.get(f.name) in (None, ""):
                problems.append(f"{f.name} is required ({f.help or f.type})")
        if form.needs_review and not review_at:
            problems.append("review_at is required: the date it is looked at again, so nothing runs forever")
        if form.needs_source and not source:
            problems.append("a source is required: who said it or how it is known")
    if source is not None:
        if not isinstance(source, dict) or source.get("type") not in SOURCE_TYPES:
            problems.append(f"source.type must be one of {', '.join(SOURCE_TYPES)}")
    if problems:
        raise FormError(f"{form.label} ({form.name}): " + "; ".join(problems) + ".")
    return form.name, kind, status, clean


def oversized(item: dict) -> list[tuple[str, int, int]]:
    """An item's text fields past their size: (field, length, limit)."""
    form = FORMS.get(item.get("form", ""))
    return [(f.name, len(str(item[f.name])), f.max) for f in (form.fields if form else ())
            if f.max and item.get(f.name) and len(str(item[f.name])) > f.max]


# --- what an aim takes (omgång 18) -------------------------------------------------------------

UNITS = {"dag": 1, "dagar": 1, "day": 1, "days": 1, "vecka": 7, "veckor": 7, "week": 7, "weeks": 7,
         "månad": 30, "månader": 30, "month": 30, "months": 30}
HAS = {"ja": "ja", "yes": "ja", "nej": "nej", "no": "nej", "delvis": "delvis", "partly": "delvis", "okänt": "okänt", "unknown": "okänt"}
TAKES_LINE = re.compile(
    r"^(?P<what>.+?)\s*[·|]\s*(?P<n>\d+)\s*(?P<unit>[a-zåäö]+)\s*[·|]\s*(?:has|har)\s*:?\s*(?P<has>[a-zåäö]+)\s*[·|]\s*"
    r"(?:before|före)\s*:?\s*(?P<before>\d{4}-\d\d-\d\d|#[A-Z]\d+|[-—])"
    r"(?:\s*\((?:flyttad från|moved from)\s+(?P<moved>\d{4}-\d\d-\d\d)\))?\s*$", re.I)


@dataclass(frozen=True)
class Need:
    """One thing an aim takes: what, how many days it takes to prepare, whether the owner has it, and what it must be
    ready before (a day, an item, or nothing known). `moved_from`: the first day of the office's own that it had,
    when that has slipped (agent/forms.py, slips)."""
    what: str
    days: int
    has: str
    before: str | None
    moved_from: str | None = None

    def line(self) -> str:
        n, unit = (self.days // 30, ("månad", "månader")) if self.days >= 30 and self.days % 30 == 0 else \
                  (self.days // 7, ("vecka", "veckor")) if self.days >= 7 and self.days % 7 == 0 else (self.days, ("dag", "dagar"))
        moved = f" (flyttad från {self.moved_from})" if self.moved_from else ""
        return f"{self.what} · {n} {unit[n != 1]} · har: {self.has} · före: {self.before or '-'}{moved}"


def takes(text: str | None) -> list[Need]:
    """An aim's `takes`, line by line. Raises ValueError naming each line that doesn't read as the form says."""
    out, bad = [], []
    for raw in (text or "").splitlines():
        line = raw.strip().lstrip("-•* ").strip()
        if not line:
            continue
        m = TAKES_LINE.match(line)
        unit = UNITS.get(m["unit"].lower()) if m else None
        has = HAS.get(m["has"].lower()) if m else None
        if not (m and unit and has):
            bad.append(line[:80])
            continue
        before = m["before"] if m["before"] not in ("-", "—") else None
        out.append(Need(m["what"].strip(), int(m["n"]) * unit, has, before.upper() if before and before.startswith("#") else before,
                        m["moved"]))
    if bad:
        raise ValueError("each line reads 'what · how long to prepare (N dagar|veckor|månader) · har: ja|nej|delvis|okänt · "
                         "före: YYYY-MM-DD, #id or -'; these don't: " + " / ".join(repr(b) for b in bad))
    return out


def slips(old: str | None, new: str | None) -> tuple[str, list[str], list[str]]:
    """What a change to `takes` does to its dates (omgång 19: a check that counts days was met by moving the days).

    A day with a source (#id: a deadline, an opportunity, a step) is not the office's to move: it moves when its source
    does. A day of the office's own may move later, but that is a slip and is kept as one: the line remembers the first
    day ("flyttad från"), so every view shows it, and the writer says why. Returns the new text with that kept, what
    can't be done, and the slips."""
    try:
        before = {n.what.casefold(): n for n in takes(old)}
    except ValueError:
        before = {}
    lines, problems, slipped = [], [], []
    for n in takes(new):
        o = before.get(n.what.casefold())
        sourced = lambda x: bool(x) and x.startswith("#")
        if o and sourced(o.before) and n.before != o.before and not sourced(n.before):
            problems.append(f"'{n.what}' must be ready before {o.before}, a day with a source: it moves only when "
                            f"{o.before} does. If it no longer holds, point to what replaced it or remove the line")
        elif o and o.before and not sourced(o.before) and not sourced(n.before) and (n.before or "9999") > o.before:
            n = replace(n, moved_from=o.moved_from or o.before)
            slipped.append(f"'{n.what}' {n.moved_from} → {n.before or '-'}")
        elif o and o.moved_from and not n.moved_from and n.before != o.moved_from and not sourced(n.before):
            n = replace(n, moved_from=o.moved_from)   # a rewrite keeps the first day
        lines.append(n.line())
    return "\n".join(lines), problems, slipped


def _value(f: Field, value):
    if f.type == "int":
        return int(value)
    if f.type == "bool":
        return bool(value)
    if f.type == "date":
        return date.fromisoformat(str(value)[:10]).isoformat()
    if f.type == "datetime":
        return datetime.fromisoformat(str(value)).isoformat(timespec="minutes")
    if f.type == "enum":
        if value not in f.choices:
            raise ValueError(f"must be one of {', '.join(f.choices)}")
        return value
    if f.type == "url":
        if not str(value).startswith(("http://", "https://")):
            raise ValueError("must be a web address")
        return str(value)
    if f.type == "takes":
        return "\n".join(n.line() for n in takes(str(value)))
    return str(value).strip()
