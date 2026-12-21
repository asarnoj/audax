import pytest

from agent import voi
from agent.db import Database
from agent.items import Items


@pytest.fixture
async def db(tmp_path):
    d = Database(tmp_path / "t.db")
    await d.open()
    yield d
    await d.close()


async def lean(db, belief, n, decision="now"):
    for i in range(n):
        c = await db.execute("INSERT INTO candidates (kind, title, body) VALUES ('opportunity', ?, '')", (f"c{belief}{i}",))
        await db.execute("INSERT INTO belief_uses (belief_id, candidate_id, module, decision) VALUES (?, ?, 'dispatcher@1', ?)",
                         (belief, c, decision))


async def test_an_uncertain_belief_much_rests_on_is_worth_asking_and_the_owners_words_are_not(db):
    items = Items(db)
    guess = await items.create("belief", "Fynd går ut när de kommer", "manager", kind="practice", owner="manager", source={"type": "assumed"})
    said = await items.create("belief", "Nattro från 22", "manager", kind="preference", owner="manager", source={"type": "owner"})
    little = await items.create("belief", "Korta meddelanden", "manager", kind="practice", owner="manager", source={"type": "assumed"})
    await lean(db, guess, 12)
    await lean(db, said, 30)
    await lean(db, little, 1)
    found = await voi.worth_asking(db, "manager")
    assert [x["item"]["id"] for x in found] == [guess]   # the owner's words are settled; one decision is not worth a question
    assert found[0]["value"] == pytest.approx(6.0) and found[0]["cost"] == pytest.approx(0.5)
    text = await voi.for_review(db, "manager")
    assert f"#U{guess}" in text and "12 beslut" in text and "Värde 6.0" in text
    await items.create("question", "Vill du ha fynd samlade?", "manager", kind="intent", parent=guess,
                       data={"to": "owner", "why": "desken skickar efter det"})
    assert await voi.worth_asking(db, "manager") == []   # asked about: not raised again until the belief changes


async def test_a_belief_its_decisions_bear_out_needs_no_question(db):
    items = Items(db)
    b = await items.create("belief", "Jobb i Stockholm", "manager", kind="pattern", owner="manager", source={"type": "observed"},
                           data={"observations": "\n".join(f"2026-12-{d:02d} svarade gärna" for d in range(1, 21))})
    await lean(db, b, 4)
    assert await voi.worth_asking(db, "manager") == []   # 20 for, 0 against: doubt 1/22, four uses are worth 0.18
