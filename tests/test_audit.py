"""Omgång 17, B: once a week a run reads what the roles read and names what contradicts itself or has passed."""

from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from agent import audit, docket
from agent.db import Database
from agent.items import Items
from agent.prompts import DIR as PROMPTS

NOW = datetime(2026, 12, 3, 23, 30, tzinfo=ZoneInfo("Europe/Stockholm"))


@pytest.fixture
async def db(tmp_path):
    d = Database(tmp_path / "t.db")
    await d.open()
    yield d
    await d.close()


class Gate:
    def __init__(self, out):
        self.out, self.tasks = out, []

    async def run(self, task):
        self.tasks.append(task)
        return SimpleNamespace(structured=self.out, is_error=False, error=None)


SETTINGS = SimpleNamespace(models=SimpleNamespace(reflect="opus"))


async def night_prompt(db, kind, text):
    await db.execute("INSERT INTO claude_runs (kind, prompt) VALUES (?, ?)", (kind, text))


def test_the_material_leaves_out_the_engines_instructions_and_shows_a_repeated_line_once():
    instruction = next(x.strip() for x in (PROMPTS / "director.md").read_text().splitlines() if len(x.strip()) > 60 and "{" not in x)
    profile = "- Har valt Data science-spåret; ML är fortfarande ganska nytt för hen #U38"
    text = audit.material({"director_understand": f"{instruction}\n{profile}\n#S7 Trackval: inte valt",
                           "manager": f"{profile}\nPolicy: kort"})
    assert instruction not in text
    assert text.count(profile) == 1 and "#S7 Trackval" in text and "Policy: kort" in text
    assert "What director_understand read" in text and "What manager read" in text


async def test_an_id_goes_to_the_role_that_owns_it_and_a_file_to_the_role_named(db):
    goal = await Items(db).create("aim", "Utbyte", "director", kind="goal", owner="director")
    mission_like = await Items(db).create("step", "Kolla Collide", "director", owner="researcher", data={"action": "research", "done_when": "x"},
                                          review_at="2026-12-01")
    assert await audit.role_for(db, {"where": f"#S{goal}", "role": "manager"}) == "director"
    assert await audit.role_for(db, {"where": f"#T{mission_like}"}) == "researcher"
    assert await audit.role_for(db, {"where": "policy.md", "role": "manager"}) == "manager"
    assert await audit.role_for(db, {"where": "#S99999", "role": "assistant"}) == "assistant"   # no such item: the named role
    assert await audit.role_for(db, {"where": "någonstans", "role": "nobody"}) == "director"


async def test_each_find_becomes_a_numbered_line_for_its_owner_once_a_week(db):
    goal = await Items(db).create("aim", "Utbyte", "director", kind="goal", owner="director")
    await night_prompt(db, "director_understand", f"#S{goal} Trackval: inte valt\n#U38 Har valt Data science")
    found = [{"where": f"#S{goal}", "role": "director", "says": "Julius har inte sagt vad hen valt",
              "but": "#U38: valde Data science 17 okt", "fix": "Track vald: Data science"},
             {"where": "mission jobs-internships", "role": "researcher", "says": "Följ THS Armada (17–18 nov)", "but": "har passerat"},
             {"where": "direction/now.md", "role": "director", "says": "#T279 24 nov", "but": "passerat utan att det syns"}]
    gate = Gate({"found": found, "summary": "Mest sant, tre saker gamla."})
    assert await audit.run(db, gate, SETTINGS, "Kim", NOW)
    task = gate.tasks[0]
    assert task.kind == "audit" and task.allowed_tools == [] and "Trackval" in task.prompt and "2026-12-03" in task.prompt
    director = (await docket.open_points(db, "director"))[0]
    assert director["kind"] == "audit" and "2 sak(er)" in director["title"]
    assert docket.numbers_in(director["basis"]) == {1, 2} and "nu: Track vald" in director["basis"]
    assert "Armada" in (await docket.open_points(db, "researcher"))[0]["basis"]
    assert await audit.run(db, gate, SETTINGS, "Kim", NOW + timedelta(days=3)) and len(gate.tasks) == 1   # not due again
    assert await audit.run(db, gate, SETTINGS, "Kim", NOW + timedelta(days=3), forced=True) and len(gate.tasks) == 2
    assert await audit.run(db, gate, SETTINGS, "Kim", NOW + timedelta(days=11)) and len(gate.tasks) == 3


async def test_nothing_to_read_is_done_and_a_failed_run_is_tried_again(db):
    gate = Gate({"found": [], "summary": ""})
    assert await audit.run(db, gate, SETTINGS, "Kim", NOW) and gate.tasks == []   # no night prompts yet
    await night_prompt(db, "manager", "Policy: kort")
    bad = Gate(None)
    assert not await audit.run(db, bad, SETTINGS, "Kim", NOW) and await db.kv_get(audit.KEY) is None
