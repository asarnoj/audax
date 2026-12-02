import pytest

from agent import questions, trail
from agent.db import Database
from agent.due import review
from agent.items import Items
from agent.office_tools import office_tools


@pytest.fixture
async def db(tmp_path):
    d = Database(tmp_path / "t.db")
    await d.open()
    trail.attach(d)
    Items.watchers = [questions.route]
    yield d
    Items.watchers = []
    trail.attach(None)
    await d.close()


def text(out):
    return out["content"][0]["text"]


async def test_a_question_to_the_world_becomes_a_step_and_its_result_the_answer(db):
    director = {t.name: t for t in office_tools(db, "director")}
    out = await director["find_out"].handler({"what": "Finns det keramik-prova-på i Stockholm i november?", "why": "Alex vill börja",
                                              "guess": "Troligen, osäker", "settles_it": "Ett datum och en länk", "ask": "world"})
    assert "Researcher is on it" in text(out)
    q = (await Items(db).find("question"))[0]
    [step] = await Items(db).find("step", owner="researcher")
    assert q["status"] == "asked" and step["parent_id"] == q["id"] and step["done_when"] == "Ett datum och en länk"
    await Items(db).update(step["id"], "researcher", status="done", data={"result": "Drop-in varannan tisdag, https://x"})
    q = await Items(db).get(q["id"])
    assert q["status"] == "answered" and "Drop-in" in q["answer"]
    assert "Det du vill veta" not in await review(db, "director", __import__("datetime").datetime.now())


async def test_a_question_to_another_role_is_in_its_review_and_it_may_answer(db):
    manager = {t.name: t for t in office_tools(db, "manager")}
    await manager["find_out"].handler({"what": "Är Alex mitt i en tentaperiod nu?", "why": "Takten", "guess": "Nej", "ask": "director"})
    q = (await Items(db).find("question"))[0]
    from datetime import datetime

    assert f"#Q{q['id']} från manager" in await review(db, "director", datetime.now())
    assert f"#Q{q['id']} till director" in await review(db, "manager", datetime.now()) and "gissning: Nej" in await review(db, "manager", datetime.now())
    director = {t.name: t for t in office_tools(db, "director")}
    out = await director["update"].handler({"id": f"#Q{q['id']}", "status": "answered", "fields": {"answer": "Nej, tentorna är klara"}})
    assert "Not changed" not in text(out)


async def test_an_experiment_that_served_a_question_answers_it(db):
    researcher = {t.name: t for t in office_tools(db, "researcher")}
    await researcher["find_out"].handler({"what": "Ger Reddit-trådar om Stockholmsjobb något?", "why": "Ny sorts källa", "guess": "Kanske", "ask": "self"})
    q = (await Items(db).find("question"))[0]
    e = await Items(db).create("experiment", "Pröva r/stockholm", "researcher", kind="explore", owner="researcher", parent=q["id"],
                               review_at="2026-11-07", data={"hypothesis": "h", "intervention": "i", "measure": "m"})
    await Items(db).update(e, "researcher", status="dropped", data={"outcome": "Inget relevant på två veckor", "decision": "Släpp"})
    assert "Inget relevant" in (await Items(db).get(q["id"]))["answer"]


async def test_the_chat_asks_researcher_for_the_owner_and_the_answer_goes_to_them(db, monkeypatch):
    from datetime import datetime, timedelta

    from agent import tools as tools_mod
    from agent.due import Calendar, starter
    from agent.tools import TurnContext, build_chat_tools

    woken = []
    Items.watchers = [questions.route, starter(lambda role, why: woken.append(role))]
    captured = {}
    real = tools_mod.create_sdk_mcp_server
    monkeypatch.setattr(tools_mod, "create_sdk_mcp_server", lambda name, version="1.0.0", tools=None: captured.setdefault("t", tools) and real(name, version=version, tools=tools))
    build_chat_tools(db, TurnContext())
    q_tools = {t.name: t for t in captured["t"]}
    out = await q_tools["ask_researcher"].handler({"question": "Vem är kursansvarig för DD2420, och vilken mejladress har hen?",
                                                   "why": "Vill fråga varför kursen läggs ner", "settles_it": "Namn och mejl, med källa"})
    assert "Researcher is finding it out" in text(out) and woken == ["researcher"]   # woken at once
    [step] = await Items(db).find("step", owner="researcher")
    await Items(db).update(step["id"], "researcher", status="done", data={"result": "Kursansvarig: N.N., nn@kth.se (kth.se/student/kurser/kurs/DD2420)"})
    [tell] = await Items(db).find("step", owner="assistant")
    assert tell["action"] == "tell_owner" and "DD2420" in tell["title"]
    spoken = []

    async def speak(instruction, about=frozenset()):
        spoken.append(instruction)
        return [1]

    await Calendar(db, "Europe/Stockholm", wake=lambda r, w: None, speak=speak).tick(datetime.now(__import__("zoneinfo").ZoneInfo("Europe/Stockholm")) + timedelta(minutes=1))
    assert "nn@kth.se" in spoken[0]


async def test_the_assistants_own_questions_to_the_world_stay_its_own(db):
    assistant = {t.name: t for t in office_tools(db, "assistant")}
    await assistant["find_out"].handler({"what": "Hur ofta uppdateras KTH:s kurssidor?", "why": "Ditt eget", "guess": "Sällan", "ask": "world"})
    [step] = await Items(db).find("step", owner="researcher")
    await Items(db).update(step["id"], "researcher", status="done", data={"result": "Varje termin"})
    assert await Items(db).find("step", owner="assistant") == []
