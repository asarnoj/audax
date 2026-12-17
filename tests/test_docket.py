"""Omgång 16, stage 1: points that need an answer, the aging of the office's work, lessons where they are needed,
fields that hold where things stand, links the code makes, saved questions, the three parts and the measure."""

import json
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from agent import docket, parts, points, routines, threads, trail
from agent.db import Database
from agent.forms import FormError
from agent.items import Items
from agent.office_tools import office_tools

TZ = ZoneInfo("Europe/Stockholm")


@pytest.fixture
async def db(tmp_path, monkeypatch):
    d = Database(tmp_path / "t.db")
    await d.open()
    trail.attach(d)
    monkeypatch.setattr(Items, "watchers", list(points.WATCHERS))
    yield d
    trail.attach(None)
    await d.close()


def text(out) -> str:
    return out["content"][0]["text"]


async def test_a_point_stays_until_it_is_answered_and_its_basis_is_written_in(db):
    pid = await docket.raise_point(db, "researcher", "x", "failing", "Bolaget går inte att läsa", "Fel: 404")
    assert await docket.raise_point(db, "researcher", "x", "failing", "Bolaget går inte att läsa", "Fel: 410") == pid   # one matter, one point
    shown = await docket.render(db, "researcher")
    assert f"D{pid}" in shown and "Fel: 410" in shown and "answer" in shown
    for _ in range(docket.SHOWN_TOO_OFTEN):   # three runs started with it
        await docket.shown_in(db, shown)
    assert f"D{pid} hos researcher" in await docket.unanswered(db)   # Manager sees what slides by
    with pytest.raises(ValueError):
        await docket.answer(db, "researcher", pid, "kept", "")   # a note is needed
    with pytest.raises(ValueError):
        await docket.answer(db, "director", pid, "kept", "ok")   # only its own
    await docket.answer(db, "researcher", pid, "later", "väntar på svar", later="2099-01-01")
    assert await docket.render(db, "researcher") == ""   # not before its day
    assert f"D{pid}" in await docket.render(db, "researcher", today=date(2099, 1, 2))
    await docket.answer(db, "researcher", pid, "struck", "struken")
    assert await docket.render(db, "researcher", today=date(2099, 1, 2)) == ""
    assert await docket.raise_point(db, "researcher", "x", "failing", "igen", quiet_days=3) == 0   # answered lately: not asked again at once
    again = await docket.raise_point(db, "researcher", "x", "failing", "igen", "Fel: 404", quiet_days=3, persists=True)
    assert again and "Svarat" in (await docket.get(db, again))["basis"] and "struken" in (await docket.get(db, again))["basis"]
    # a lasting state answered as handled, still there: asked at once, with what was answered beside it
    await docket.raise_point(db, "researcher", "x", "failing", "igen", "Fel: 404", quiet_days=3, persists=True)
    assert "struken" in (await docket.get(db, again))["basis"]   # the next reading keeps the answer beside it


async def test_points_with_a_last_day_come_first_and_the_rest_wait_counted(db):
    await docket.raise_point(db, "director", "a", "aging", "Utan dag", "x" * 400, weight=5)
    await docket.raise_point(db, "director", "b", "lesson", "Med dag", "y", due="2026-11-20")
    shown = await docket.render(db, "director", budget=300)
    assert "Med dag" in shown and "Utan dag" not in shown and "1 punkt(er) till" in shown   # nothing dropped in silence


async def test_a_failing_watched_entry_is_a_point_that_resolves_when_it_reads_again(db, tmp_path, monkeypatch):
    from agent import watching
    from agent.sources import connectors
    from agent.sources.streams import StreamConfig

    (tmp_path / "w.yaml").write_text("companies:\n- name: Bra AB\n  ats: lever\n  slug: bra\n- name: Borta AB\n  ats: ashby\n  slug: borta\n")
    monkeypatch.setattr(connectors, "WATCHLIST", tmp_path / "w.yaml")

    async def fetch(c, client):
        if c.name == "Borta AB":
            raise RuntimeError("404 Not Found")
        return []

    monkeypatch.setattr(connectors, "fetch_company_jobs", fetch)
    config = StreamConfig(id="watchlist-jobs", type="ats", url="", params={"locations": ["Stockholm"], "roles": ["intern"]})
    await connectors.poll_ats(config, None)
    await watching.record_entries(db, "watchlist-jobs")
    [p] = await docket.open_points(db, "researcher")
    assert "Borta AB" in p["title"] and "404" in p["basis"] and "aldrig läst" in p["basis"]

    async def fixed(c, client):
        return []

    monkeypatch.setattr(connectors, "fetch_company_jobs", fixed)
    await connectors.poll_ats(config, None)
    await watching.record_entries(db, "watchlist-jobs")
    assert await docket.open_points(db, "researcher") == []   # reads again: the matter cleared by itself


async def test_when_the_owners_words_change_each_role_with_work_for_them_gets_one_point_beside_it(db):
    await routines.put_mission(db, {"id": "jobs", "goal": "Sommarjobb", "queries": ["QA OR cybersecurity intern"], "interval_days": 1}, "researcher")
    items = Items(db)
    await items.create("belief", "Inte intresserad av säkerhet", "assistant", kind="preference", source={"type": "owner", "quote": "inte säkerhet"})
    [p] = await docket.open_points(db, "researcher")
    assert p["kind"] == "aging" and "cybersecurity" in p["basis"] and "Inte intresserad av säkerhet" in p["basis"]
    assert await docket.open_points(db, "director") == []   # no work of its own that acts: nothing to ask
    await items.create("belief", "Vill ha deltid", "assistant", kind="preference", source={"type": "owner", "quote": "deltid"})
    [p] = await docket.open_points(db, "researcher")   # gathered in the open point, not a new one per change
    assert "Vill ha deltid" in p["basis"] and "säkerhet" in p["basis"] and "(2)" in p["title"]
    await items.create("belief", "Gillar korta svar", "director", kind="pattern", source={"type": "inferred"})
    assert "korta svar" not in (await docket.open_points(db, "researcher"))[0]["basis"]   # an interpretation is not the owner's words
    assert "[1] " in p["basis"]   # the work beside the words is numbered, to be judged line by line
    with pytest.raises(ValueError, match="off"):
        await docket.answer(db, "researcher", p["id"], "changed", "strök säkerhetsfrågan")   # which line?
    with pytest.raises(ValueError, match="name its numbers"):
        await docket.answer(db, "researcher", p["id"], "changed", "strök säkerhetsfrågan", off=[])
    await docket.answer(db, "researcher", p["id"], "changed", "strök säkerhetsfrågan", off=[1])
    assert (await docket.get(db, p["id"]))["answer"].startswith("Håller inte: 1.")
    assert await docket.open_points(db, "researcher") == []
    assert await points.seed_aging(db) == 2   # the first start sets the last week's words beside the work once more
    assert "deltid" in (await docket.open_points(db, "researcher"))[0]["basis"]


async def test_closing_an_experiment_asks_what_was_learned_and_the_lesson_meets_the_next_like_it(db, tmp_path):
    items = Items(db)
    eid = await items.create("experiment", "Söka på bolagens karriärsidor", "researcher", kind="improve",
                             data={"hypothesis": "fler praktikplatser", "intervention": "karriärsidor", "measure": "behållna fynd"},
                             review_at="2026-11-20")
    await items.update(eid, "researcher", status="dropped", data={"decision": "gav bara heltidsjobb"}, note="inget behölls")
    [p] = await docket.open_points(db, "researcher")
    assert p["kind"] == "lesson" and "gav bara heltidsjobb" in p["basis"] and "inget behölls" in p["basis"]
    tools = {t.name: t for t in office_tools(db, "researcher", memory=tmp_path)}
    out = text(await tools["answer"].handler({"id": f"D{p['id']}", "decision": "lesson", "note": "lärdom",
                                              "lesson": "Karriärsidor ger mest heltid; sommarpraktik kräver egna sökord"}))
    assert "Lesson kept as #U" in out
    lesson = (await items.find("belief", kind="practice"))[0]
    assert {l["to_id"] for l in await items.links(lesson["id"])} >= {eid}   # learned from the experiment
    out = text(await tools["create"].handler({"form": "experiment", "kind": "improve", "title": "Söka på karriärsidor igen",
                                              "fields": {"hypothesis": "h", "intervention": "i", "measure": "m"}, "review_at": "2026-12-01"}))
    assert "Tidigare prövat" in out and f"#E{eid}" in out and "gav bara heltidsjobb" in out


async def test_a_field_holds_where_things_stand_and_the_old_text_is_kept_in_the_history(db):
    items = Items(db)
    with pytest.raises(FormError, match="limit is 400"):
        await items.create("aim", "Mål", "director", kind="goal", data={"why": "x" * 500}, check_rights=True)
    gid = await items.create("aim", "Mål", "system", kind="goal", data={"why": "x" * 500}, owner="director")   # the engine's own writes are not held
    assert await points.sweep_oversized(db, "director") == 1
    [p] = await docket.open_points(db, "director")
    assert p["kind"] == "oversized" and "why 500" in p["basis"]
    with pytest.raises(FormError, match="give a note"):
        await items.update(gid, "director", data={"why": "Kort läge"}, check_rights=True)
    await items.update(gid, "director", data={"why": "Kort läge"}, note="historiken flyttad", check_rights=True)
    [h] = [h for h in await items.history(gid) if h["changes"] and "was" in h["changes"]]
    assert json.loads(h["changes"])["was"]["why"] == "x" * 500
    assert await docket.open_points(db, "director") == []   # within size again: resolved


async def test_the_code_links_what_a_text_names_by_id(db):
    items = Items(db)
    oid = await items.create("opportunity", "Praktik", "researcher", kind="job", data={"url": "https://x/1", "organization": "X"})
    gid = await items.create("aim", "Sommarjobb", "director", kind="goal", data={"about": f"deadline står på #O{oid}; inte #S{oid}"})
    assert [(l["to_id"], l["relation"]) for l in await items.links(gid)] == [(oid, "mentions")]   # the letter must match the form


async def test_a_saved_question_is_followed_and_shown_with_what_it_finds(db):
    items = Items(db)
    await items.create("opportunity", "Snart", "researcher", kind="job", data={"url": "https://x/1", "organization": "X",
                                                                               "deadline": f"{datetime.now():%Y-%m-%d}"})
    await items.create("opportunity", "Långt borta", "researcher", kind="job", data={"url": "https://x/2", "organization": "Y",
                                                                                     "deadline": "2099-01-01"})
    tools = {t.name: t for t in office_tools(db, "researcher")}
    out = text(await tools["follow"].handler({"name": "deadline snart", "question": {"form": "opportunity", "open": True, "within_days": 21},
                                              "why": "hinna söka"}))
    assert "Snart" in out and "Långt borta" not in out
    bad = text(await tools["follow"].handler({"name": "fel", "question": {"sql": "x"}, "why": "x"}))
    assert "Not saved" in bad
    review = await threads.for_review(db, "researcher", datetime.now(TZ))
    assert "deadline snart" in review and "Snart" in review
    await tools["follow"].handler({"name": "deadline snart", "stop": True, "why": "klart"})
    assert await threads.for_review(db, "researcher", datetime.now(TZ)) == ""


async def test_what_we_know_is_the_skills_areas_with_the_owners_words_first(db):
    items = Items(db)
    await items.create("belief", "Vill ha korta meddelanden", "assistant", kind="preference", data={"area": "communication"},
                       source={"type": "owner"})
    await items.create("belief", "Gillar spelutveckling", "director", kind="hypothesis", data={"area": "interests"}, source={"type": "inferred"})
    await items.create("belief", "Älskar ljud", "assistant", kind="preference", data={"area": "interests"}, source={"type": "owner"})
    deliver = await parts.known(db, "deliver")
    assert "korta meddelanden" in deliver and "spelutveckling" not in deliver   # the voice gets how the owner wants it
    search = await parts.known(db, "research")
    assert search.index("Älskar ljud") < search.index("spelutveckling") and "korta meddelanden" not in search
    await items.create("belief", "Banker", "assistant", kind="preference", data={"area": "not_interested"}, source={"type": "owner"})
    search = await parts.known(db, "research")
    assert "- Inte intresserad av: Banker" in search   # the search applies it by that name
    assert search.index("Banker") < search.index("Älskar ljud")   # a no comes first: a cut takes from the end
    for i in range(80):
        await items.create("belief", f"Gillar ämne nummer {i} ganska mycket, med en lång förklaring om varför", "assistant",
                           kind="preference", data={"area": "interests"}, source={"type": "owner"})
    search = await parts.known(db, "research")
    assert "Inte intresserad av: Banker" in search and "nummer 79" in search   # the owner's words are never cut
    assert "spelutveckling" not in search and "1 tolkningar till" in search     # the interpretations give way


async def test_the_measure_counts_ids_shown_and_used(db):
    from agent import measure

    await db.execute("INSERT INTO claude_runs (kind, prompt, transcript) VALUES ('researcher_plan', ?, ?)",
                     ("Se #S5, #U31 och D7", json.dumps([{"tool": "office__read", "input": '{"id": "#S5"}'}, {"result": "#U99", "error": False}])))
    m = (await measure.runs(db, 1))["researcher_plan"]
    assert m["shown"] == 3 and m["used"] == 1 and m["fetches"] == 1
    assert "researcher_plan" in await measure.report(db, 1)


async def test_the_owners_words_are_set_beside_the_roles_own_interpretations_of_the_same_part_of_their_life(db):
    items = Items(db)
    guess = await items.create("belief", "Intressen: AI och cybersäkerhet", "assistant", kind="hypothesis", owner="assistant",
                               data={"area": "interests"}, source={"type": "inferred"})
    await items.create("belief", "Tre kontakter om dagen", "manager", kind="hypothesis", owner="manager",
                       data={"area": "interrupt"}, source={"type": "assumed"})
    await items.create("belief", "Inte intresserad av cybersäkerhet", "assistant", kind="preference",
                       data={"area": "not_interested"}, source={"type": "owner", "quote": "inte säkerhet"})
    [p] = await docket.open_points(db, "assistant")   # the interpretation's owner sees it beside the words
    assert f"#U{guess}" in p["basis"] and "Inte intresserad av cybersäkerhet" in p["basis"]
    assert await docket.open_points(db, "manager") == []   # another part of life: nothing to weigh


async def test_a_next_step_naming_what_has_closed_or_passed_is_a_point_once_per_state(db):
    items = Items(db)
    eid = await items.create("experiment", "En jam som ram", "director", kind="explore",
                             data={"hypothesis": "h", "intervention": "i", "measure": "m"}, review_at="2026-11-01")
    gid = await items.create("aim", "Spel med brodern", "director", kind="project", owner="director",
                             data={"next_step": f"Game Off delas före 1 nov som ram, se #E{eid}"})
    today = date(2026, 11, 12)
    assert await points.sweep_stale(db, "director", today) == 1
    [p] = [p for p in await docket.open_points(db, "director", today) if p["kind"] == "stale"]
    assert "1 Nov har passerat" in p["basis"] or "1 nov har passerat" in p["basis"].lower()
    await docket.answer(db, "director", p["id"], "kept", "gäller")
    assert await points.sweep_stale(db, "director", today) == 0   # answered for this state: not again
    await items.update(eid, "director", status="dropped", note="avbrutet")
    await points.sweep_stale(db, "director", today)
    [p] = [p for p in await docket.open_points(db, "director", today) if p["kind"] == "stale"]
    assert f"#E{eid} är dropped" in p["basis"]   # a new closed thing: asked again
    await items.update(gid, "director", data={"next_step": "Bygga i egen takt med brodern"}, note="ny riktning")
    await points.sweep_stale(db, "director", today)
    assert not [p for p in await docket.open_points(db, "director", today) if p["kind"] == "stale"]   # current again: resolved
    assert points.days_in("Armada 17–18 nov, ansökan 2027-01-15", today) == [date(2026, 11, 18), date(2027, 1, 15)]


async def test_the_keeper_of_the_owners_words_sees_their_older_words_a_new_one_may_replace(db):
    items = Items(db)
    old = await items.create("belief", "Får störas utom under föreläsningar", "assistant", kind="preference",
                             data={"area": "interrupt"}, source={"type": "owner", "quote": "utom föreläsningar"})
    other = await items.create("belief", "Gillar ljud", "assistant", kind="preference", data={"area": "interests"}, source={"type": "owner"})
    await db.execute("UPDATE items SET created_at = datetime('now', '-20 days') WHERE id IN (?, ?)", (old, other))
    await items.create("belief", "Audax får skriva när som helst; jag stänger av mobilen om jag inte vill bli störd", "assistant",
                       kind="preference", data={"area": "interrupt"}, source={"type": "owner", "quote": "när som helst"})
    [p] = await docket.open_points(db, "assistant")
    assert f"#U{old} Får störas utom under föreläsningar" in p["basis"] and "supersede" in p["basis"]
    assert f"#U{other}" not in p["basis"]   # another part of life
    assert await docket.open_points(db, "director") == []   # the owner's words are the Assistant's to keep


async def test_a_point_counts_as_shown_when_a_run_with_it_starts_not_when_its_prompt_is_built(db, tmp_path):
    from agent.claude_gate import ClaudeGate, ClaudeTask, Priority, RunResult

    pid = await docket.raise_point(db, "manager", "x", "aging", "Något att avgöra", "underlag")
    prompt = await docket.render(db, "manager")
    for _ in range(3):   # built and held (the budget), as through a night
        await docket.render(db, "manager")
    assert (await docket.get(db, pid))["shown"] == 0

    async def runner(task, ws, on_rl):
        return RunResult(text="")

    await ClaudeGate(db, tmp_path, runner=runner).run(ClaudeTask(kind="manager", prompt="intro\n" + prompt, priority=Priority.MANAGER))
    assert (await docket.get(db, pid))["shown"] == 1


async def test_what_the_owner_goes_for_with_nothing_under_way_is_a_point_until_a_plan_moves(db):
    """Omgång 18: the review showed what had passed or stalled, never what was missing."""
    items = Items(db)
    goal = await items.create("aim", "Betald sommarpraktik", "chat", kind="project", owner="director")
    pursuit = await items.create("aim", "H&M internship", "chat", kind="pursuit", parent=goal, data={"deadline": "2027-03-03"})
    done = await items.create("step", "Kartlägg praktik", "director", owner="researcher", parent=goal,
                              data={"action": "research", "done_when": "en lista"}, review_at="2026-11-01")
    await items.update(done, "researcher", status="done", data={"result": "tolv företag"}, note="klart")
    resting = await items.create("aim", "Spel med brodern", "director", kind="project", owner="director")
    today = date(2026, 12, 9)
    assert await points.sweep_planless(db, "director", today) == 3   # the goal, the resting one, and the pursuit with a last day
    [p] = [p for p in await docket.open_points(db, "director", today) if p["kind"] == "planless" and f"#S{goal}" in p["title"]]
    assert f"#S{pursuit}" in p["basis"] and "2027-03-03" in p["basis"] and "tolv företag" in p["basis"]
    assert "what reaching it takes" in p["basis"]

    [r] = [p for p in await docket.open_points(db, "director", today) if f"#S{resting}" in p["title"]]
    await docket.answer(db, "director", r["id"], "kept", "vilar på ägarens ord")
    await points.sweep_planless(db, "director", today)
    assert not [p for p in await docket.open_points(db, "director", today) if f"#S{resting}" in p["title"]]   # kept: not again

    with pytest.raises(ValueError, match="takes"):   # one step is not a plan: told at once what is missing
        await docket.answer(db, "director", p["id"], "changed", "lade ett steg")
    await items.update(goal, "director", data={"takes": f"Portfolio med 10 mönster · 4 veckor · har: okänt · före: #S{pursuit}"})
    step = await items.create("step", "Skissa portfolion", "director", owner="director", parent=pursuit,
                              data={"action": "other", "done_when": "utkast"}, review_at="2026-12-12")
    with pytest.raises(ValueError, match="Portfolio med 10 mönster"):   # unknown, and nothing finds out
        await docket.answer(db, "director", p["id"], "changed", "plan och steg")
    ask = await items.create("step", "Fråga om portfolion", "director", owner="assistant", parent=pursuit,
                             data={"action": "ask_owner", "done_when": "svar"}, review_at="2026-12-12")
    await docket.answer(db, "director", p["id"], "changed", "plan, steg och en fråga")
    await points.sweep_planless(db, "director", today)
    assert not [p for p in await docket.open_points(db, "director", today) if f"#S{goal}" in p["title"]]   # a plan: none
    for i in (step, ask):
        await items.update(i, "director" if i == step else "assistant", status="done", note="klart")
    await points.sweep_planless(db, "director", today)
    [again] = [p for p in await docket.open_points(db, "director", today) if f"#S{goal}" in p["title"]]   # nothing under way again
    assert "Portfolio med 10 mönster" in again["basis"] and "inget är på gång" in again["title"]
    assert again["basis"].index("Missing: nothing under it") < again["basis"].index("Done under it")   # before what a cap may cut


async def test_what_an_aim_takes_reads_as_its_form_says_and_shows_where_the_owner_is_answered(db):
    """Omgång 18: what reaching an aim takes has its own field, in a form the code can count back from."""
    from agent.forms import FormError, takes
    from agent.pursuits import Pursuits

    items = Items(db)
    goal = await items.create("aim", "Sommarpraktik", "director", kind="project", owner="director")
    with pytest.raises(FormError, match="these don't"):
        await items.update(goal, "director", data={"takes": "en portfolio, ungefär en månad"})
    await items.update(goal, "director", data={"takes": "- Portfolio | 1 month | has: unknown | before: 2027-01-05\nCV · 3 dagar · har: ja · före: -"})
    aim = await items.get(goal)
    assert aim["takes"] == "Portfolio · 1 månad · har: okänt · före: 2027-01-05\nCV · 3 dagar · har: ja · före: -"
    [n, _] = takes(aim["takes"])
    assert (n.days, n.has, n.before) == (30, "okänt", "2027-01-05")
    short = await Pursuits(db).overview(notes=False)
    assert "saknas: Portfolio (okänt, börja senast 2026-12-06)" in short and "CV" not in short   # what the owner has isn't news
    full = await Pursuits(db).overview()
    assert "Kräver: Portfolio · 1 månad · har: okänt · före: 2027-01-05 · börja senast 2026-12-06" in full and "Kräver: CV" in full


async def plan_with(db, takes_text: str, step_day: str) -> tuple[int, int]:
    items = Items(db)
    goal = await items.create("aim", "Deltidsjobb", "director", kind="goal", owner="director", data={"takes": takes_text})
    step = await items.create("step", "Fråga om schemat", "director", owner="assistant", parent=goal,
                              data={"action": "ask_owner", "done_when": "svar"}, review_at=step_day)
    return goal, step


async def test_what_an_aim_takes_must_start_before_anything_under_it_happens_is_a_point_line_by_line(db):
    """Omgång 18, C: a CV due the next day, and the step that asks about it two days later. Dated from today, for the
    answer is checked against today."""
    from datetime import timedelta

    today = date.today()
    d = lambda n: (today + timedelta(days=n)).isoformat()
    goal, step = await plan_with(db, f"Uppdaterat CV · 1 dag · har: okänt · före: {d(2)}\n"
                                     f"Ansökningar · 1 vecka · har: nej · före: {d(15)}\n"
                                     f"Körkort · 2 veckor · har: ja · före: {d(2)}\n"
                                     "Presentation · 1 dag · har: nej · före: #S999", d(3))
    assert await points.sweep_timing(db, "director", today) == 1
    [p] = [p for p in await docket.open_points(db, "director", today) if p["kind"] == "timing"]
    assert "[1] Uppdaterat CV" in p["basis"] and f"börja senast {d(1)}" in p["basis"] and f"första steget under målet: {d(3)}" in p["basis"]
    assert "[2]" not in p["basis"]   # applications start after the step; the owner has the licence; #S999 has no date
    assert p["due"] == d(1)

    with pytest.raises(ValueError, match="still don't reach"):   # 'changed' on a line that still doesn't reach
        await docket.answer(db, "director", p["id"], "changed", "flyttade", off=[1])
    await Items(db).update(step, "director", review_at=d(1), note="tidigare")
    await docket.answer(db, "director", p["id"], "changed", "frågar i morgon", off=[1])
    late = await points.late(db, await Items(db).get(goal), await points._under(db, goal), today + timedelta(days=1))
    assert not late   # the day to start has come: a step tomorrow is as soon as anything can be
    await points.sweep_timing(db, "director", today)
    assert not [p for p in await docket.open_points(db, "director", today) if p["kind"] == "timing"]


async def test_a_line_judged_to_hold_is_asked_again_only_when_its_day_to_start_comes(db):
    goal, step = await plan_with(db, "Repetera matte · 5 månader · har: delvis · före: 2027-05-15", "2026-12-27")
    await points.sweep_timing(db, "director", date(2026, 12, 10))
    [p] = [p for p in await docket.open_points(db, "director", date(2026, 12, 10)) if p["kind"] == "timing"]
    await docket.answer(db, "director", p["id"], "kept", "hen pluggar redan", off=[])
    await points.sweep_timing(db, "director", date(2026, 12, 12))
    assert not [p for p in await docket.open_points(db, "director", date(2026, 12, 12)) if p["kind"] == "timing"]
    await points.sweep_timing(db, "director", date(2026, 12, 16))   # the day to start has come: once more
    [again] = [p for p in await docket.open_points(db, "director", date(2026, 12, 16)) if p["kind"] == "timing"]
    assert "i dag eller passerat" in again["basis"]


async def test_a_line_for_a_dated_opportunity_counts_back_from_it_and_one_passed_is_stale(db):
    items = Items(db)
    o = await items.create("opportunity", "H&M internship", "researcher", kind="job", owner="researcher",
                           data={"url": "https://example.com/hm", "organization": "H&M", "deadline": "2027-01-28"})
    pursuit = await items.create("aim", "H&M internship", "director", kind="pursuit", data={"opportunity": o})
    assert await points.day_of(db, f"#S{pursuit}") == date(2027, 1, 28)
    assert await points.day_of(db, f"#O{o}") == date(2027, 1, 28)
    goal, _ = await plan_with(db, f"Portfolio · 2 veckor · har: delvis · före: #S{pursuit}\nCV · 1 dag · har: nej · före: 2026-12-01", "2027-01-01")
    sig, lines = await points.passed_in(db, await items.get(goal), date(2026, 12, 10))
    assert sig == ["2026-12-01"]   # the passed line only: the other still points forward


def test_a_day_with_a_source_stays_and_the_office_s_own_day_slips_visibly():
    from agent.forms import slips, takes

    old = "CV · 2 dagar · har: nej · före: 2026-12-12\nPortfolio · 4 veckor · har: okänt · före: #S12"
    text, problems, slipped = slips(old, "CV · 2 dagar · har: nej · före: 2026-12-18\nPortfolio · 4 veckor · har: okänt · före: #S12")
    assert not problems and slipped == ["'CV' 2026-12-12 → 2026-12-18"]
    assert "före: 2026-12-18 (flyttad från 2026-12-12)" in text
    assert takes(text)[0].moved_from == "2026-12-12"   # the kept first day reads back
    again, _, more = slips(text, text.replace("2026-12-18", "2026-12-20"))   # a second slip keeps the first day
    assert "(flyttad från 2026-12-12)" in again and more == ["'CV' 2026-12-12 → 2026-12-20"]
    kept, _, none = slips(text, text.replace(" (flyttad från 2026-12-12)", ""))   # a rewrite can't drop it
    assert "(flyttad från 2026-12-12)" in kept and not none
    _, _, earlier = slips(old, old.replace("2026-12-12", "2026-12-10"))   # sooner is no slip
    assert not earlier
    for escape in ("2027-01-30", "-"):   # a source's day can't be swapped for one of the office's own
        _, problems, _ = slips(old, old.replace("#S12", escape))
        assert problems and "#S12" in problems[0]
    _, problems, _ = slips(old, old.replace("#S12", "#S14"))   # pointing to what replaced it is fine
    assert not problems


async def test_a_role_that_moves_its_own_day_says_why(db):
    items = Items(db)
    aim = await items.create("aim", "Jobb", "director", kind="goal", owner="director",
                             data={"takes": "CV · 2 dagar · har: nej · före: 2030-01-12"})
    with pytest.raises(FormError, match="slip"):
        await items.update(aim, "director", data={"takes": "CV · 2 dagar · har: nej · före: 2030-01-18"}, check_rights=True)
    await items.update(aim, "director", data={"takes": "CV · 2 dagar · har: nej · före: 2030-01-18"},
                       note="Ägaren är bortrest till 15/1", check_rights=True)
    assert "före: 2030-01-18 (flyttad från 2030-01-12)" in (await items.get(aim))["takes"]


async def test_a_pursuit_the_owner_goes_for_with_a_last_day_ahead_gets_a_plan_that_is_the_office_s_part(db):
    """17 Dec: an application the owner meant to send was missed with no step and no word on its last day."""
    items = Items(db)
    going = await items.create("aim", "Student Researcher", "chat", kind="pursuit", owner="director", data={"deadline": "2026-12-13"})
    await items.update(going, "director", status="preparing", note="ska skicka i dag")
    later = await items.create("aim", "Stipendium", "chat", kind="pursuit", owner="director", data={"deadline": "2027-02-05"})
    undated = await items.create("aim", "Pango", "chat", kind="pursuit", owner="director")
    sent = await items.create("aim", "Brickanta", "chat", kind="pursuit", owner="director", data={"deadline": "2027-01-10"})
    await items.update(sent, "director", status="applied", note="sökt")
    passed = await items.create("aim", "Armada", "chat", kind="pursuit", owner="director", data={"deadline": "2026-11-18"})
    today = date(2026, 12, 12)
    await points.sweep_planless(db, "director", today)
    titles = " ".join(p["title"] for p in await docket.open_points(db, "director", today) if p["kind"] == "planless")
    assert f"#S{going}" in titles and f"#S{later}" in titles
    for quiet in (undated, sent, passed):   # no last day, already sent, or the day has gone
        assert f"#S{quiet}" not in titles
    [p] = [p for p in await docket.open_points(db, "director", today) if f"#S{going}" in p["title"]]
    assert "the owner does it" in p["basis"] and "2026-12-13" in p["basis"]
